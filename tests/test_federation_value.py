"""
Tests for cross-domain value transfer & currency swaps — Federation Phase 9.

Covers:
  * reserve (nostro/vostro) account convention + balances,
  * trust-scaled per-transfer and reserve limits,
  * the two-leg send/receive transfer flow (escrow -> signed Transfer ->
    credit -> signed receipt -> settle) with idempotency,
  * currency swap on receipt via published SwapRate rows,
  * the S2S ``/federation/transfer`` + ``/federation/swap-rates`` endpoints,
  * the ``/admin/federation/value/*`` administration API.

Run CI-style with file-backed SQLite (the harness disposes engines, which
breaks bare in-memory SQLite):

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/fedvalue.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/fedvalue.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_federation_value.py
"""

from decimal import Decimal
from unittest.mock import patch

from asgi_lifespan import LifespanManager
from sqlmodel import select

from txwtf.core import federation as fed
from txwtf.core import fed_value
from txwtf.core import scrip
from txwtf.core.codes import ErrorCode
from txwtf.core.db import get_session
from txwtf.core.errors import FederationError
from txwtf.core.model import FederatedPeerStatus, FederatedTransferStatus, User

# Reuse the federation DB test harness + signed-peer helper.
from tests.test_federation_propagation import (
    PeerIdentity,
    _FederationDBTest,
    get_client,
)
from tests.conftest import make_user_admin


async def _mk_user(session, username: str) -> int:
    """Create a bare local user and return its id (root context, no perms)."""
    with scrip._root_context(session):
        user = User(
            username=username,
            password="x",
            name=username,
            email=f"{username}@{_FederationDBTest.LOCAL_DOMAIN}",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
    return user.id


# ===========================================================================
# Reserve accounts & limits (core, no HTTP)
# ===========================================================================


class TestReservesAndLimits(_FederationDBTest):
    async def _peer(self, domain="peer.example", base_trust=Decimal("0.8")):
        peer = PeerIdentity(domain)
        await self._register_peer(peer, base_trust=base_trust)
        return peer

    def test_reserve_account_name(self):
        self.assertEqual(
            fed_value.reserve_account_name("Peer.Example", "scrip"),
            "__fed_reserve__:peer.example:SCRIP",
        )

    async def test_ensure_reserve_account_and_balance(self):
        await self._peer()
        async with get_session(self._db_engine) as session:
            await scrip.ensure_scrip_currency(session)
            acct = await fed_value.ensure_reserve_account(
                session, "peer.example", "SCRIP"
            )
            self.assertIsInstance(acct, int)
            bal = await fed_value.get_reserve_balance(session, "peer.example", "SCRIP")
            self.assertEqual(bal, Decimal("0"))

    async def test_transfer_and_reserve_limits_scale_with_trust(self):
        await self._peer(base_trust=Decimal("0.5"))
        async with get_session(self._db_engine) as session:
            cap = await fed_value.transfer_limit_for(session, "peer.example")
            reserve = await fed_value.reserve_limit_for(session, "peer.example")
            # base per-tx 10000 * 0.5 == 5000; reserve 100000 * 0.5 == 50000.
            self.assertEqual(cap, Decimal("5000.0000000000"))
            self.assertEqual(reserve, Decimal("50000.0000000000"))

    async def test_min_trust_floor_rejects_low_trust_peer(self):
        # Trust below the 0.25 transfer floor -> receive/send should refuse.
        await self._peer(base_trust=Decimal("0.1"))
        async with get_session(self._db_engine) as session:
            with self.assertRaises(FederationError) as ctx:
                await fed_value._ensure_min_trust(session, "peer.example")
            self.assertEqual(ctx.exception.args[0], ErrorCode.FederationUntrustedPeer)


# ===========================================================================
# Swap rates (core)
# ===========================================================================


class TestSwapRates(_FederationDBTest):
    async def test_publish_and_get_swap_rate(self):
        async with get_session(self._db_engine) as session:
            row = await fed_value.publish_swap_rate(
                session, "GOLD", "SCRIP", Decimal("2.5"), spread=Decimal("0.02")
            )
            self.assertEqual(row.from_currency, "GOLD")
            self.assertEqual(row.to_currency, "SCRIP")
            got = await fed_value.get_swap_rate(session, "gold", "scrip")
            self.assertIsNotNone(got)
            self.assertEqual(got.rate, Decimal("2.5"))
            # Reverse pair is not defined.
            self.assertIsNone(await fed_value.get_swap_rate(session, "SCRIP", "GOLD"))

    async def test_publish_swap_rate_rejects_same_currency(self):
        async with get_session(self._db_engine) as session:
            with self.assertRaises(FederationError) as ctx:
                await fed_value.publish_swap_rate(
                    session, "SCRIP", "SCRIP", Decimal("1")
                )
            self.assertEqual(ctx.exception.args[0], ErrorCode.FederationInvalidEnvelope)

    def test_apply_swap_math(self):
        credited, fee = fed_value._apply_swap(
            Decimal("100"), Decimal("2"), Decimal("0.03")
        )
        # gross 200, fee 6, credited 194.
        self.assertEqual(credited, Decimal("194.0000000000"))
        self.assertEqual(fee, Decimal("6.0000000000"))


# ===========================================================================
# Receive transfer (core) — credits a local user from the vostro reserve
# ===========================================================================


class TestReceiveTransfer(_FederationDBTest):
    async def _seed(self, base_trust=Decimal("0.8")):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, base_trust=base_trust)
        async with get_session(self._db_engine) as session:
            await scrip.ensure_scrip_currency(session)
            await _mk_user(session, "alice")
        return peer

    def _transfer_env(self, peer, *, amount="100", currency="SCRIP", recipient=None):
        recipient = recipient or f"@alice@{self.LOCAL_DOMAIN}"
        object_id = fed.make_object_id(peer.domain, fed_value.TRANSFER_OBJ_TYPE)
        env = fed.build_envelope(
            object_id=object_id,
            origin=peer.domain,
            activity=fed_value.TRANSFER_ACTIVITY,
            obj_type=fed_value.TRANSFER_OBJ_TYPE,
            actor=f"@bob@{peer.domain}",
            audience=[recipient],
            payload={
                "sender": f"@bob@{peer.domain}",
                "recipient": recipient,
                "currency": currency,
                "amount": amount,
                "memo": "hi",
            },
        )
        return peer.sign_envelope(env)

    async def test_receive_credits_recipient_and_issues_receipt(self):
        peer = await self._seed()
        env = self._transfer_env(peer, amount="100")
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, peer.domain)
            receipt = await fed_value.receive_transfer(session, env, p)
            self.assertEqual(receipt["credited_currency"], "SCRIP")
            self.assertEqual(Decimal(receipt["credited_amount"]), Decimal("100"))
            self.assertIsNotNone(receipt["receipt_id"])
        # Alice's balance went up; the vostro reserve went negative by 100.
        async with get_session(self._db_engine) as session:
            with scrip._root_context(session):
                bank = scrip.Bank(session)
                alice_acct = await bank.account("alice")
                bal = await bank.balance(alice_acct, "SCRIP")
            self.assertEqual(bal, Decimal("100"))
            reserve_bal = await fed_value.get_reserve_balance(
                session, peer.domain, "SCRIP"
            )
            self.assertEqual(reserve_bal, Decimal("-100"))

    async def test_receive_is_idempotent(self):
        peer = await self._seed()
        env = self._transfer_env(peer, amount="50")
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, peer.domain)
            r1 = await fed_value.receive_transfer(session, env, p)
            r2 = await fed_value.receive_transfer(session, env, p)
            self.assertEqual(r1["receipt_id"], r2["receipt_id"])
        # Only credited once.
        async with get_session(self._db_engine) as session:
            with scrip._root_context(session):
                bank = scrip.Bank(session)
                alice_acct = await bank.account("alice")
                bal = await bank.balance(alice_acct, "SCRIP")
            self.assertEqual(bal, Decimal("50"))

    async def test_receive_rejects_over_cap(self):
        peer = await self._seed(base_trust=Decimal("0.5"))  # cap 5000
        env = self._transfer_env(peer, amount="6000")
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, peer.domain)
            with self.assertRaises(FederationError) as ctx:
                await fed_value.receive_transfer(session, env, p)
            self.assertEqual(
                ctx.exception.args[0], ErrorCode.FederationTransferLimitExceeded
            )

    async def test_receive_unsupported_currency_rejected(self):
        peer = await self._seed()
        # Restrict supported currencies to SCRIP; send GOLD with no swap.
        async with get_session(self._db_engine) as session:
            await fed_value.set_supported_currencies(session, ["SCRIP"])
        env = self._transfer_env(peer, amount="10", currency="GOLD")
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, peer.domain)
            with self.assertRaises(FederationError) as ctx:
                await fed_value.receive_transfer(session, env, p)
            self.assertEqual(
                ctx.exception.args[0], ErrorCode.FederationCurrencyUnsupported
            )

    async def test_receive_applies_swap_when_currency_needs_conversion(self):
        peer = await self._seed()
        async with get_session(self._db_engine) as session:
            await scrip.ensure_scrip_currency(session)
            await fed_value.set_supported_currencies(session, ["SCRIP"])
            await fed_value.publish_swap_rate(
                session, "GOLD", "SCRIP", Decimal("2"), spread=Decimal("0")
            )
        env = self._transfer_env(peer, amount="10", currency="GOLD")
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, peer.domain)
            receipt = await fed_value.receive_transfer(session, env, p)
            # 10 GOLD * 2 == 20 SCRIP (no spread).
            self.assertEqual(receipt["credited_currency"], "SCRIP")
            self.assertEqual(Decimal(receipt["credited_amount"]), Decimal("20"))
            self.assertEqual(Decimal(receipt["swap_rate"]), Decimal("2"))

    async def test_receive_rejects_unknown_local_recipient(self):
        # Peer + scrip seeded, but no local user named "ghost".
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, base_trust=Decimal("0.8"))
        async with get_session(self._db_engine) as session:
            await scrip.ensure_scrip_currency(session)
        env = self._transfer_env(
            peer, amount="10", recipient=f"@ghost@{self.LOCAL_DOMAIN}"
        )
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, peer.domain)
            with self.assertRaises(FederationError) as ctx:
                await fed_value.receive_transfer(session, env, p)
            self.assertEqual(
                ctx.exception.args[0], ErrorCode.FederationObjectUnavailable
            )

    async def test_receive_rejects_non_local_recipient(self):
        # Recipient domain is neither local nor routable -> the transfer cannot
        # be delivered, so transit is refused (no route toward the recipient).
        peer = await self._seed()
        env = self._transfer_env(peer, amount="10", recipient="@alice@somewhere.else")
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, peer.domain)
            with self.assertRaises(FederationError) as ctx:
                await fed_value.receive_transfer(session, env, p)
            self.assertEqual(ctx.exception.args[0], ErrorCode.FederationPeerNotFound)

    async def test_receive_supported_currency_credited_directly(self):
        # A non-empty supported list that INCLUDES the sent currency must credit
        # it directly with no swap leg.
        peer = await self._seed()
        async with get_session(self._db_engine) as session:
            await fed_value.set_supported_currencies(session, ["SCRIP"])
        env = self._transfer_env(peer, amount="25", currency="SCRIP")
        async with get_session(self._db_engine) as session:
            p = await fed.get_peer(session, peer.domain)
            receipt = await fed_value.receive_transfer(session, env, p)
            self.assertEqual(receipt["credited_currency"], "SCRIP")
            self.assertEqual(Decimal(receipt["credited_amount"]), Decimal("25"))
            self.assertIsNone(receipt["swap_rate"])


# ===========================================================================
# Full two-leg send/receive flow (in-process delivery)
# ===========================================================================


class TestSendTransfer(_FederationDBTest):
    async def _seed_sender_side(self, base_trust=Decimal("0.9")):
        """Register the peer and fund a local user with scrip to escrow."""
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, base_trust=base_trust)
        async with get_session(self._db_engine) as session:
            await scrip.ensure_scrip_currency(session)
            uid = await _mk_user(session, "carol")
            await scrip.mint_scrip(session, uid, Decimal("500"), "test")
        return peer, uid

    async def test_send_escrows_and_settles_on_ok_receipt(self):
        peer, uid = await self._seed_sender_side()

        async def deliver(url, envelope, headers):
            # Simulate the peer accepting and returning a signed receipt.
            return {
                "ok": True,
                "status_code": 200,
                "body": {
                    "receipt_id": "peer.example/value.receipt/abc",
                    "credited_currency": "SCRIP",
                    "credited_amount": "100",
                },
            }

        async with get_session(self._db_engine) as session:
            record = await fed_value.send_transfer(
                session,
                from_user_id=uid,
                from_actor=f"@carol@{self.LOCAL_DOMAIN}",
                to_actor="@bob@peer.example",
                amount=Decimal("100"),
                currency="SCRIP",
                deliver=deliver,
            )
            self.assertEqual(record.status, FederatedTransferStatus.SETTLED)
            self.assertEqual(record.receipt_id, "peer.example/value.receipt/abc")
        # Carol debited 100 (500 -> 400); nostro reserve holds +100.
        async with get_session(self._db_engine) as session:
            with scrip._root_context(session):
                bank = scrip.Bank(session)
                carol_acct = await bank.account("carol")
                bal = await bank.balance(carol_acct, "SCRIP")
            self.assertEqual(bal, Decimal("400"))
            reserve_bal = await fed_value.get_reserve_balance(
                session, "peer.example", "SCRIP"
            )
            self.assertEqual(reserve_bal, Decimal("100"))

    async def test_send_refunds_escrow_on_delivery_failure(self):
        peer, uid = await self._seed_sender_side()

        async def deliver(url, envelope, headers):
            return {"ok": False, "status_code": 502, "body": {}}

        async with get_session(self._db_engine) as session:
            record = await fed_value.send_transfer(
                session,
                from_user_id=uid,
                from_actor=f"@carol@{self.LOCAL_DOMAIN}",
                to_actor="@bob@peer.example",
                amount=Decimal("100"),
                currency="SCRIP",
                deliver=deliver,
            )
            self.assertEqual(record.status, FederatedTransferStatus.REFUNDED)
        # Carol's balance is restored to 500; reserve back to 0.
        async with get_session(self._db_engine) as session:
            with scrip._root_context(session):
                bank = scrip.Bank(session)
                carol_acct = await bank.account("carol")
                bal = await bank.balance(carol_acct, "SCRIP")
            self.assertEqual(bal, Decimal("500"))
            reserve_bal = await fed_value.get_reserve_balance(
                session, "peer.example", "SCRIP"
            )
            self.assertEqual(reserve_bal, Decimal("0"))

    async def test_send_rejects_over_cap(self):
        peer, uid = await self._seed_sender_side(base_trust=Decimal("0.3"))  # cap 3000

        async def deliver(url, envelope, headers):
            return {"ok": True, "status_code": 200, "body": {}}

        async with get_session(self._db_engine) as session:
            with self.assertRaises(FederationError) as ctx:
                await fed_value.send_transfer(
                    session,
                    from_user_id=uid,
                    from_actor=f"@carol@{self.LOCAL_DOMAIN}",
                    to_actor="@bob@peer.example",
                    amount=Decimal("4000"),
                    currency="SCRIP",
                    deliver=deliver,
                )
            self.assertEqual(
                ctx.exception.args[0], ErrorCode.FederationTransferLimitExceeded
            )

    async def test_send_rejects_local_recipient(self):
        # A recipient on our OWN domain is not a cross-domain transfer.
        peer, uid = await self._seed_sender_side()

        async def deliver(url, envelope, headers):
            return {"ok": True, "status_code": 200, "body": {}}

        async with get_session(self._db_engine) as session:
            with self.assertRaises(FederationError) as ctx:
                await fed_value.send_transfer(
                    session,
                    from_user_id=uid,
                    from_actor=f"@carol@{self.LOCAL_DOMAIN}",
                    to_actor=f"@dave@{self.LOCAL_DOMAIN}",
                    amount=Decimal("10"),
                    currency="SCRIP",
                    deliver=deliver,
                )
            self.assertEqual(ctx.exception.args[0], ErrorCode.FederationInvalidEnvelope)

    async def test_send_rejects_nonpositive_amount(self):
        peer, uid = await self._seed_sender_side()

        async def deliver(url, envelope, headers):
            return {"ok": True, "status_code": 200, "body": {}}

        async with get_session(self._db_engine) as session:
            with self.assertRaises(FederationError) as ctx:
                await fed_value.send_transfer(
                    session,
                    from_user_id=uid,
                    from_actor=f"@carol@{self.LOCAL_DOMAIN}",
                    to_actor="@bob@peer.example",
                    amount=Decimal("0"),
                    currency="SCRIP",
                    deliver=deliver,
                )
            self.assertEqual(ctx.exception.args[0], ErrorCode.FederationInvalidEnvelope)

    async def test_send_rejects_untrusted_peer(self):
        # Peer below the transfer trust floor must be refused on the send path.
        peer, uid = await self._seed_sender_side(base_trust=Decimal("0.1"))

        async def deliver(url, envelope, headers):
            return {"ok": True, "status_code": 200, "body": {}}

        async with get_session(self._db_engine) as session:
            with self.assertRaises(FederationError) as ctx:
                await fed_value.send_transfer(
                    session,
                    from_user_id=uid,
                    from_actor=f"@carol@{self.LOCAL_DOMAIN}",
                    to_actor="@bob@peer.example",
                    amount=Decimal("10"),
                    currency="SCRIP",
                    deliver=deliver,
                )
            self.assertEqual(ctx.exception.args[0], ErrorCode.FederationUntrustedPeer)

    async def test_send_rejects_over_reserve_ceiling(self):
        # With a small reserve ceiling, a second escrow that pushes the nostro
        # balance past the ceiling is refused even though each fits the per-tx
        # cap.
        peer, uid = await self._seed_sender_side()
        async with get_session(self._db_engine) as session:
            # Ceiling = reserve_max * trust = 150 * 0.9 = 135.
            await fed_value.set_fed_setting(session, "reserve_max", "150")

        async def deliver(url, envelope, headers):
            return {"ok": True, "status_code": 200, "body": {}}

        async with get_session(self._db_engine) as session:
            first = await fed_value.send_transfer(
                session,
                from_user_id=uid,
                from_actor=f"@carol@{self.LOCAL_DOMAIN}",
                to_actor="@bob@peer.example",
                amount=Decimal("100"),
                currency="SCRIP",
                deliver=deliver,
            )
            self.assertEqual(first.status, FederatedTransferStatus.SETTLED)
            # Reserve now holds 100; a second 100 would reach 200 > 135.
            with self.assertRaises(FederationError) as ctx:
                await fed_value.send_transfer(
                    session,
                    from_user_id=uid,
                    from_actor=f"@carol@{self.LOCAL_DOMAIN}",
                    to_actor="@bob@peer.example",
                    amount=Decimal("100"),
                    currency="SCRIP",
                    deliver=deliver,
                )
            self.assertEqual(
                ctx.exception.args[0], ErrorCode.FederationReserveLimitExceeded
            )


# ===========================================================================
# Value helpers, supported-currency policy & reconciliation (core, no HTTP)
# ===========================================================================


class TestValueHelpersAndReconcile(_FederationDBTest):
    def test_split_actor_variants(self):
        self.assertEqual(
            fed_value._split_actor("@bob@peer.example"), ("bob", "peer.example")
        )
        # Leading @ optional; domain is normalized to lower case.
        self.assertEqual(
            fed_value._split_actor("bob@Peer.Example"), ("bob", "peer.example")
        )

    def test_split_actor_rejects_bad_format(self):
        with self.assertRaises(FederationError) as ctx:
            fed_value._split_actor("nobody")
        self.assertEqual(ctx.exception.args[0], ErrorCode.FederationInvalidEnvelope)

    async def test_supported_currencies_default_empty_and_roundtrip(self):
        async with get_session(self._db_engine) as session:
            # Default (unset) is empty == "accept any currency".
            self.assertEqual(await fed_value.supported_currencies(session), [])
            saved = await fed_value.set_supported_currencies(
                session, [" scrip ", "gold", ""]
            )
            # Cleaned, upper-cased, blanks dropped.
            self.assertEqual(saved, ["SCRIP", "GOLD"])
            self.assertEqual(
                await fed_value.supported_currencies(session), ["SCRIP", "GOLD"]
            )

    async def test_reconcile_empty_when_no_reserves(self):
        async with get_session(self._db_engine) as session:
            self.assertEqual(await fed_value.reconcile_reserves(session), [])

    async def test_reconcile_reports_inbound_credit_and_lists_transfer(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, base_trust=Decimal("0.8"))
        async with get_session(self._db_engine) as session:
            await scrip.ensure_scrip_currency(session)
            await _mk_user(session, "alice")
            object_id = fed.make_object_id(peer.domain, fed_value.TRANSFER_OBJ_TYPE)
            env = peer.sign_envelope(
                fed.build_envelope(
                    object_id=object_id,
                    origin=peer.domain,
                    activity=fed_value.TRANSFER_ACTIVITY,
                    obj_type=fed_value.TRANSFER_OBJ_TYPE,
                    actor=f"@bob@{peer.domain}",
                    audience=[f"@alice@{self.LOCAL_DOMAIN}"],
                    payload={
                        "sender": f"@bob@{peer.domain}",
                        "recipient": f"@alice@{self.LOCAL_DOMAIN}",
                        "currency": "SCRIP",
                        "amount": "100",
                    },
                )
            )
            p = await fed.get_peer(session, peer.domain)
            await fed_value.receive_transfer(session, env, p)

        async with get_session(self._db_engine) as session:
            # get_transfer / list_transfers see the inbound record.
            rec = await fed_value.get_transfer(session, object_id)
            self.assertIsNotNone(rec)
            self.assertEqual(rec.direction, "in")
            inbound = await fed_value.list_transfers(session, direction="in")
            self.assertTrue(any(t.object_id == object_id for t in inbound))
            # Reconciliation reports the credited amount for this peer/currency.
            rows = await fed_value.reconcile_reserves(session)
            row = next(
                r
                for r in rows
                if r["peer_domain"] == "peer.example" and r["currency"] == "SCRIP"
            )
            self.assertEqual(Decimal(row["credited_in"]), Decimal("100"))


# ===========================================================================
# S2S endpoints (HTTP)
# ===========================================================================


class TestS2SValueEndpoints(_FederationDBTest):
    async def test_transfer_endpoint_credits_and_receipts(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, base_trust=Decimal("0.9"))
        async with get_session(self._db_engine) as session:
            await scrip.ensure_scrip_currency(session)
            await _mk_user(session, "alice")

        object_id = fed.make_object_id(peer.domain, fed_value.TRANSFER_OBJ_TYPE)
        env = fed.build_envelope(
            object_id=object_id,
            origin=peer.domain,
            activity=fed_value.TRANSFER_ACTIVITY,
            obj_type=fed_value.TRANSFER_OBJ_TYPE,
            actor=f"@bob@{peer.domain}",
            audience=[f"@alice@{self.LOCAL_DOMAIN}"],
            payload={
                "sender": f"@bob@{peer.domain}",
                "recipient": f"@alice@{self.LOCAL_DOMAIN}",
                "currency": "SCRIP",
                "amount": "42",
                "memo": None,
            },
        )
        signed = peer.sign_envelope(env)
        raw = fed._canonical_bytes(signed)
        headers = peer.request_headers("POST", "/federation/transfer", raw)

        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.post(
                    "/federation/transfer", content=raw, headers=headers
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["credited_currency"], "SCRIP")
                self.assertEqual(Decimal(body["credited_amount"]), Decimal("42"))
                self.assertIsNotNone(body["receipt_id"])

    async def test_transfer_endpoint_rejects_unsigned_body(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, base_trust=Decimal("0.9"))
        # Build a body but sign the request with the WRONG body digest.
        object_id = fed.make_object_id(peer.domain, fed_value.TRANSFER_OBJ_TYPE)
        env = peer.sign_envelope(
            fed.build_envelope(
                object_id=object_id,
                origin=peer.domain,
                activity=fed_value.TRANSFER_ACTIVITY,
                obj_type=fed_value.TRANSFER_OBJ_TYPE,
                actor=f"@bob@{peer.domain}",
                audience=[f"@alice@{self.LOCAL_DOMAIN}"],
                payload={
                    "sender": f"@bob@{peer.domain}",
                    "recipient": f"@alice@{self.LOCAL_DOMAIN}",
                    "currency": "SCRIP",
                    "amount": "42",
                },
            )
        )
        raw = fed._canonical_bytes(env)
        bad_headers = peer.request_headers("POST", "/federation/transfer", b"different")
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.post(
                    "/federation/transfer", content=raw, headers=bad_headers
                )
                self.assertEqual(resp.status_code, 401, resp.text)

    async def test_swap_rates_endpoint_lists_enabled(self):
        async with get_session(self._db_engine) as session:
            await fed_value.publish_swap_rate(
                session, "GOLD", "SCRIP", Decimal("2"), spread=Decimal("0.01")
            )
            await fed_value.publish_swap_rate(
                session, "SILVER", "SCRIP", Decimal("1"), enabled=False
            )
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.get("/federation/swap-rates")
                self.assertEqual(resp.status_code, 200, resp.text)
                rates = resp.json()["rates"]
                pairs = {(r["from_currency"], r["to_currency"]) for r in rates}
                self.assertIn(("GOLD", "SCRIP"), pairs)
                self.assertNotIn(("SILVER", "SCRIP"), pairs)  # disabled hidden


# ===========================================================================
# Admin API (HTTP)
# ===========================================================================


class TestAdminValueAPI(_FederationDBTest):
    async def _admin_token(self, manager_app) -> str:
        from txwtf.core import gen_user

        fakeuser = gen_user()
        async with get_client(manager_app) as ac:
            reg = await ac.post(
                "/user/register",
                json={
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                    "add_user_to_default_group": True,
                },
            )
            self.assertEqual(reg.status_code, 200, reg.text)
            login = await ac.post(
                "/user/login",
                json={
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                },
            )
            self.assertEqual(login.status_code, 200, login.text)
            token = login.json()["token"]
        async with get_session(self._db_engine) as session:
            row = (
                await session.exec(
                    select(User).where(User.username == fakeuser.username)
                )
            ).first()
            await make_user_admin(session, row.id)
        return token

    async def test_value_settings_get_and_update(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            token = await self._admin_token(manager.app)
            headers = {"Authorization": f"Bearer {token}"}
            async with get_client(manager.app, headers=headers) as ac:
                resp = await ac.get("/admin/federation/value/settings")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertIn("transfer_max_per_tx", resp.json())

                upd = await ac.put(
                    "/admin/federation/value/settings",
                    json={
                        "transfer_max_per_tx": "5000",
                        "supported_currencies": ["SCRIP", "GOLD"],
                    },
                )
                self.assertEqual(upd.status_code, 200, upd.text)
                self.assertEqual(upd.json()["transfer_max_per_tx"], "5000")
                self.assertEqual(upd.json()["supported_currencies"], ["SCRIP", "GOLD"])

    async def test_swap_rate_upsert_and_list(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            token = await self._admin_token(manager.app)
            headers = {"Authorization": f"Bearer {token}"}
            async with get_client(manager.app, headers=headers) as ac:
                up = await ac.put(
                    "/admin/federation/value/swap-rates",
                    json={
                        "from_currency": "GOLD",
                        "to_currency": "SCRIP",
                        "rate": "2.5",
                        "spread": "0.02",
                    },
                )
                self.assertEqual(up.status_code, 200, up.text)
                self.assertEqual(up.json()["rate"], "2.5")

                listed = await ac.get("/admin/federation/value/swap-rates")
                self.assertEqual(listed.status_code, 200, listed.text)
                self.assertTrue(
                    any(r["from_currency"] == "GOLD" for r in listed.json()["rates"])
                )

    async def test_reserves_and_transfers_and_reconcile(self):
        # Seed an inbound transfer so reserves/transfers/reconcile have data.
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, base_trust=Decimal("0.9"))
        async with get_session(self._db_engine) as session:
            await scrip.ensure_scrip_currency(session)
            await _mk_user(session, "alice")
            object_id = fed.make_object_id(peer.domain, fed_value.TRANSFER_OBJ_TYPE)
            env = peer.sign_envelope(
                fed.build_envelope(
                    object_id=object_id,
                    origin=peer.domain,
                    activity=fed_value.TRANSFER_ACTIVITY,
                    obj_type=fed_value.TRANSFER_OBJ_TYPE,
                    actor=f"@bob@{peer.domain}",
                    audience=[f"@alice@{self.LOCAL_DOMAIN}"],
                    payload={
                        "sender": f"@bob@{peer.domain}",
                        "recipient": f"@alice@{self.LOCAL_DOMAIN}",
                        "currency": "SCRIP",
                        "amount": "100",
                    },
                )
            )
            p = await fed.get_peer(session, peer.domain)
            await fed_value.receive_transfer(session, env, p)

        async with LifespanManager(self._app, startup_timeout=30) as manager:
            token = await self._admin_token(manager.app)
            headers = {"Authorization": f"Bearer {token}"}
            async with get_client(manager.app, headers=headers) as ac:
                reserves = await ac.get("/admin/federation/value/reserves")
                self.assertEqual(reserves.status_code, 200, reserves.text)
                self.assertTrue(
                    any(
                        r["peer_domain"] == "peer.example"
                        for r in reserves.json()["reserves"]
                    )
                )

                transfers = await ac.get("/admin/federation/value/transfers")
                self.assertEqual(transfers.status_code, 200, transfers.text)
                self.assertGreaterEqual(len(transfers.json()["transfers"]), 1)

                recon = await ac.get("/admin/federation/value/reconcile")
                self.assertEqual(recon.status_code, 200, recon.text)
                self.assertTrue(
                    any(
                        row["peer_domain"] == "peer.example"
                        for row in recon.json()["rows"]
                    )
                )

    async def test_requires_auth(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.get("/admin/federation/value/settings")
                self.assertIn(resp.status_code, (401, 403), resp.text)


# ===========================================================================
# User-facing wallet transfer endpoints (Phase 9 follow-up)
# ===========================================================================


class TestUserWalletTransferEndpoints(_FederationDBTest):
    """HTTP tests for the JWT-authenticated ``/wallet/federation/*`` routes."""

    _PASSWORD = "Passw0rd@wallet"

    async def _register_and_login(self, ac, username="wallet_carol"):
        from txwtf.core import register_user

        async with get_session(self._db_engine) as session:
            user = await register_user(
                session,
                username,
                self._PASSWORD,
                self._PASSWORD,
                username,
                f"{username}@{self.LOCAL_DOMAIN}",
                add_user_to_default_group=True,
            )
            await scrip.ensure_scrip_currency(session)
            await scrip.mint_scrip(session, user.id, Decimal("500"), "test")
        resp = await ac.post(
            "/user/login",
            json={"username": username, "password": self._PASSWORD},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return user, resp.json()["token"]

    async def test_wallet_transfer_settles_and_lists(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, base_trust=Decimal("0.9"))

        async def fake_deliver(peer_row, envelope, headers, *, deliver=None):
            return {
                "ok": True,
                "status_code": 200,
                "body": {
                    "receipt_id": "peer.example/value.receipt/xyz",
                    "credited_currency": "SCRIP",
                    "credited_amount": "100",
                },
            }

        with patch.object(fed_value, "_deliver_transfer", fake_deliver):
            async with LifespanManager(self._app, startup_timeout=30) as manager:
                async with get_client(manager.app) as ac:
                    _user, token = await self._register_and_login(ac)
                    auth = {"Authorization": f"Bearer {token}"}
                    resp = await ac.post(
                        "/wallet/federation/transfer",
                        json={
                            "to_actor": "@bob@peer.example",
                            "amount": "100",
                            "currency": "SCRIP",
                            "memo": "coffee",
                        },
                        headers=auth,
                    )
                    self.assertEqual(resp.status_code, 200, resp.text)
                    body = resp.json()
                    self.assertEqual(body["status"], "settled")
                    self.assertEqual(body["recipient"], "@bob@peer.example")
                    self.assertEqual(Decimal(body["amount"]), Decimal("100"))
                    self.assertEqual(body["memo"], "coffee")
                    self.assertEqual(
                        body["receipt_id"], "peer.example/value.receipt/xyz"
                    )

                    listed = await ac.get("/wallet/federation/transfers", headers=auth)
                    self.assertEqual(listed.status_code, 200, listed.text)
                    transfers = listed.json()["transfers"]
                    self.assertEqual(len(transfers), 1)
                    self.assertEqual(transfers[0]["direction"], "out")
                    self.assertEqual(transfers[0]["recipient"], "@bob@peer.example")

    async def test_wallet_transfer_requires_auth(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.post(
                    "/wallet/federation/transfer",
                    json={
                        "to_actor": "@bob@peer.example",
                        "amount": "10",
                        "currency": "SCRIP",
                    },
                )
                self.assertIn(resp.status_code, (401, 403), resp.text)

    async def test_wallet_transfer_validates_body(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                _user, token = await self._register_and_login(ac)
                auth = {"Authorization": f"Bearer {token}"}
                resp = await ac.post(
                    "/wallet/federation/transfer",
                    json={"amount": "10", "currency": "SCRIP"},
                    headers=auth,
                )
                self.assertEqual(resp.status_code, 400, resp.text)

    async def test_wallet_transfer_rejects_local_recipient(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                _user, token = await self._register_and_login(ac)
                auth = {"Authorization": f"Bearer {token}"}
                resp = await ac.post(
                    "/wallet/federation/transfer",
                    json={
                        "to_actor": f"@dave@{self.LOCAL_DOMAIN}",
                        "amount": "10",
                        "currency": "SCRIP",
                    },
                    headers=auth,
                )
                self.assertGreaterEqual(resp.status_code, 400, resp.text)
