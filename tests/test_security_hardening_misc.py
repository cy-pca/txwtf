"""Anti-regression security tests for miscellaneous hardening findings.

Each test exercises the security property such that REVERTING the corresponding
fix would make the test FAIL. Wherever possible the test runs at the CORE level
(a fresh in-memory engine, no FastAPI lifespan) so it is fast and locally
runnable. The few tests that genuinely need the running app (``create_app`` +
``LifespanManager``) are grouped in classes flagged ``CI-ONLY`` in their
docstring.

Findings proven here
---------------------
* #21  JWT-secret startup guard (``txwtf/api/__init__.py::create_app``): a
    missing ``TXWTF_API_JWT_SECRET`` is a hard error under ``TXWTF_ENV=production``
    (fail closed), and only a soft ephemeral fallback in dev/test.

* #49  init-db has no hardcoded root password (``txwtf/__main__.py::init_db``):
    creating the root user without an explicit password is rejected; the old
    default ``***REMOVED***`` is never substituted.

* #11  Withdrawal atomic claim (``txwtf/core/wallet/withdrawal.py::
    process_approved_withdrawal``): a withdrawal that is NOT ``APPROVED`` is
    never re-debited / re-broadcast (guard + ``UPDATE ... WHERE status=APPROVED``
    claim).

* #43  Unbounded-limit clamp (``txwtf/core/__init__.py::get_system_log``): an
    enormous ``limit`` returns at most the 1000-row cap; a negative ``limit`` is
    clamped to >= 1 (never "unlimited").

* #42  Image decompression-bomb cap (``txwtf/core/storage.py``): an image whose
    declared dimensions exceed ``MAX_IMAGE_PIXELS`` is rejected (fails closed) by
    ``_open_image_safely``; ``downsample_image`` returns the original bytes.

* #41  Encrypted-media upload size cap (``txwtf/api/media_store.py::
    _read_upload_capped``): reading an upload over the cap raises the media
    size-limit error (mapped to HTTP 413).

* #19  ``update_post`` pre-authz (``txwtf/core/social.py::update_post``): a
    non-owner, non-admin caller is denied with ``PostAccessDeniedError`` before
    any content processing / outbound OG fetch.

* #23  Mailbox alias domain restriction (``txwtf/api/mailbox.py::
    create_my_alias``): minting an alias on a domain the caller's mailbox does
    not own is rejected with 403.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple

import pytest
from sqlmodel import select

from txwtf.core import (
    gen_user,
    get_system_log,
    register_user,
    set_session_user,
)
from txwtf.core.bank import Bank
from txwtf.core.codes import ErrorCode
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.errors import BankError, MediaStoreError
from txwtf.core.model import (
    BankAccount,
    ExternalWithdrawal,
    Post,
    SystemLog,
    WalletConfig,
    WithdrawalStatus,
)
from txwtf.core.social import (
    PostAccessDeniedError,
    create_post,
    update_post,
)
from txwtf.core.wallet.withdrawal import process_approved_withdrawal

# =============================================================================
# Shared core-level helpers (mirrors tests/test_wallet.py)
# =============================================================================


@asynccontextmanager
async def _create_engine():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    try:
        yield engine
    finally:
        await engine.dispose()


def _wallet_defaults() -> Dict[str, Any]:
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


async def _ensure_wallet_config(engine, currency_symbol: str = "BTC") -> WalletConfig:
    async with get_session(engine) as session:
        stmt = select(WalletConfig).where(
            WalletConfig.currency_symbol == currency_symbol
        )
        existing = (await session.exec(stmt)).first()
        if existing:
            return existing
        config = WalletConfig(currency_symbol=currency_symbol, **_wallet_defaults())
        session.add(config)
        await session.commit()
        await session.refresh(config)
        return config


async def _register_test_user(engine) -> Tuple[int, int]:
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
        return user.id, account.id


async def _ensure_currency(engine, symbol: str) -> None:
    async with get_session(engine) as session:
        bank = Bank(session)
        try:
            await bank.create_currency(
                symbol, description=symbol, max_issuance=Decimal("1000000")
            )
        except BankError:
            await bank.set_currency_max_issuance(symbol, Decimal("1000000"))


async def _fund_account(engine, account_id: int, symbol: str, amount: Decimal) -> None:
    async with get_session(engine) as session:
        bank = Bank(session)
        bank_account_id = await bank.get_bank_account_id()
        await bank.allow_negative(bank_account_id, symbol, True, Decimal("1000000"))
        await bank.transfer(bank_account_id, account_id, amount, symbol)


class _CountingRPC:
    """Async RPC stub that counts broadcasts (``send_to_address``)."""

    def __init__(self, *, send_txid: str = "broadcast-tx") -> None:
        self._send_txid = send_txid
        self.send_count = 0
        self.last_send: Optional[Dict[str, Any]] = None

    async def __aenter__(self) -> "_CountingRPC":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:  # pragma: no cover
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
        self.send_count += 1
        self.last_send = {"address": address, "amount": amount}
        return self._send_txid


# =============================================================================
# #21 - JWT-secret startup guard  (CORE-LEVEL: no lifespan needed)
# =============================================================================


class TestJwtSecretStartupGuard:
    """``create_app`` refuses to start without an explicit JWT secret in prod.

    Locally runnable: ``create_app`` is a synchronous constructor and the guard
    fires (or not) before the lifespan ever runs. Reverting the guard would let
    the production branch fall through to an ephemeral ``gen_secret()`` and the
    ``raises`` test would fail.
    """

    def test_missing_jwt_secret_in_production_raises(self, monkeypatch):
        from txwtf.api import create_app

        monkeypatch.setenv("TXWTF_ENV", "production")
        monkeypatch.delenv("TXWTF_API_JWT_SECRET", raising=False)
        # Ensure the dev/test escape hatches are OFF so the prod branch applies.
        monkeypatch.delenv("TXWTF_DEBUG", raising=False)
        monkeypatch.delenv("TXWTF_TEST_MODE", raising=False)

        with pytest.raises(RuntimeError) as exc_info:
            create_app()
        assert "TXWTF_API_JWT_SECRET" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_explicit_jwt_secret_in_production_does_not_raise(self, monkeypatch):
        from txwtf.api import create_app

        monkeypatch.setenv("TXWTF_ENV", "production")
        monkeypatch.setenv("TXWTF_API_JWT_SECRET", "unit-test-secret-value")
        monkeypatch.delenv("TXWTF_DEBUG", raising=False)
        monkeypatch.delenv("TXWTF_TEST_MODE", raising=False)

        app = create_app()
        assert app is not None

    @pytest.mark.asyncio
    async def test_missing_jwt_secret_in_dev_does_not_raise(self, monkeypatch):
        from txwtf.api import create_app

        monkeypatch.setenv("TXWTF_ENV", "development")
        monkeypatch.delenv("TXWTF_API_JWT_SECRET", raising=False)
        monkeypatch.delenv("TXWTF_DEBUG", raising=False)
        monkeypatch.delenv("TXWTF_TEST_MODE", raising=False)

        # Non-production: an ephemeral secret is generated (with a warning),
        # not a hard error.
        app = create_app()
        assert app is not None


# =============================================================================
# #49 - init-db has no hardcoded root password  (CORE-LEVEL: CliRunner)
# =============================================================================


def _fake_init_results() -> Dict[str, Any]:
    """A complete ``initialize_system`` result dict so ``init_db`` can print."""
    return {
        "tables_created": True,
        "system_user_created": True,
        "default_group_created": True,
        "admin_group_created": True,
        "default_avatar_created": False,
        "default_avatar_file_id": None,
        "root_user_created": True,
        "root_user_id": 123,
        "errors": [],
    }


class TestInitDbNoHardcodedPassword:
    """The ``init-db`` CLI must not fabricate a root password.

    Locally runnable via ``click.testing.CliRunner``. ``initialize_system`` is
    monkeypatched so no real DB init is required and we can observe exactly what
    (if anything) the CLI would have created. Reverting the fix restores both the
    guard removal AND the ``***REMOVED***`` default, so the ``requires``
    test flips to exit-code 0 with the mock invoked.
    """

    def test_init_db_without_password_is_rejected(self, monkeypatch, tmp_path):
        import txwtf.core
        from txwtf.__main__ import root
        from click.testing import CliRunner

        calls: List[Dict[str, Any]] = []

        async def _fake_initialize_system(engine, **kwargs):
            calls.append(kwargs)
            return _fake_init_results()

        monkeypatch.setattr(txwtf.core, "initialize_system", _fake_initialize_system)
        monkeypatch.delenv("TXWTF_ROOT_PASSWORD", raising=False)

        runner = CliRunner()
        result = runner.invoke(
            root,
            ["init-db", "--db-file", str(tmp_path / "t.db")],
            env={"TXWTF_ROOT_PASSWORD": None},
        )

        # The guard must abort before any user is created.
        assert result.exit_code != 0
        assert "root-password" in result.output.lower()
        # The old hardcoded default must never appear or be used.
        assert "***REMOVED***" not in result.output
        assert calls == []

    def test_init_db_with_password_creates_root(self, monkeypatch, tmp_path):
        import txwtf.core
        from txwtf.__main__ import root
        from click.testing import CliRunner

        calls: List[Dict[str, Any]] = []

        async def _fake_initialize_system(engine, **kwargs):
            calls.append(kwargs)
            return _fake_init_results()

        monkeypatch.setattr(txwtf.core, "initialize_system", _fake_initialize_system)
        monkeypatch.delenv("TXWTF_ROOT_PASSWORD", raising=False)

        runner = CliRunner()
        result = runner.invoke(
            root,
            [
                "init-db",
                "--db-file",
                str(tmp_path / "t.db"),
                "--root-password",
                "ExplicitPass123$",
            ],
            env={"TXWTF_ROOT_PASSWORD": None},
        )

        assert result.exit_code == 0, result.output
        assert len(calls) == 1
        # The explicitly supplied password is used verbatim -- never the default.
        assert calls[0]["root_password"] == "ExplicitPass123$"
        assert calls[0]["root_password"] != "***REMOVED***"

    def test_init_db_skip_root_user_needs_no_password(self, monkeypatch, tmp_path):
        import txwtf.core
        from txwtf.__main__ import root
        from click.testing import CliRunner

        calls: List[Dict[str, Any]] = []

        async def _fake_initialize_system(engine, **kwargs):
            calls.append(kwargs)
            return _fake_init_results()

        monkeypatch.setattr(txwtf.core, "initialize_system", _fake_initialize_system)
        monkeypatch.delenv("TXWTF_ROOT_PASSWORD", raising=False)

        runner = CliRunner()
        result = runner.invoke(
            root,
            ["init-db", "--db-file", str(tmp_path / "t.db"), "--skip-root-user"],
            env={"TXWTF_ROOT_PASSWORD": None},
        )

        assert result.exit_code == 0, result.output
        assert len(calls) == 1
        assert calls[0]["skip_root_user"] is True
        assert not calls[0]["root_password"]


# =============================================================================
# #11 - Withdrawal atomic claim / no double-process  (CORE-LEVEL)
# =============================================================================


class TestWithdrawalNoDoubleProcess:
    """``process_approved_withdrawal`` only ever processes an APPROVED row once.

    Locally runnable (mirrors tests/test_wallet.py). Reverting #11 (dropping the
    APPROVED-only guard and the ``UPDATE ... WHERE status=APPROVED`` claim) would
    re-debit and re-broadcast, failing these tests.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status",
        [WithdrawalStatus.PROCESSING, WithdrawalStatus.FAILED],
    )
    async def test_non_approved_withdrawal_is_not_processed(self, monkeypatch, status):
        async with _create_engine() as engine:
            user_id, account_id = await _register_test_user(engine)
            await _ensure_wallet_config(engine)
            await _ensure_currency(engine, "BTC")
            await _fund_account(engine, account_id, "BTC", Decimal("1.5"))

            rpc = _CountingRPC()
            monkeypatch.setattr(
                "txwtf.core.wallet.withdrawal.get_rpc_client",
                lambda config, endpoint=None: rpc,
            )

            async with get_session(engine) as session:
                withdrawal = ExternalWithdrawal(
                    user_id=user_id,
                    account_id=account_id,
                    currency_symbol="BTC",
                    to_address="bc1qdestination",
                    amount=Decimal("0.5"),
                    network_fee=Decimal("0.0001"),
                    total_deducted=Decimal("0.5001"),
                    estimated_fee_rate=Decimal("0.0001"),
                    status=status,
                )
                session.add(withdrawal)
                await session.commit()
                await session.refresh(withdrawal)

                bank = Bank(session)
                balance_before = await bank.balance(account_id, "BTC")

                # A row that is not APPROVED must be a no-op: no debit, no
                # broadcast, and its status left untouched.
                await process_approved_withdrawal(session, withdrawal)

                balance_after = await bank.balance(account_id, "BTC")

            assert rpc.send_count == 0
            assert rpc.last_send is None
            assert balance_before == balance_after

            async with get_session(engine) as session:
                fresh = await session.get(ExternalWithdrawal, withdrawal.id)
                assert fresh.status == status

    @pytest.mark.asyncio
    async def test_approved_withdrawal_is_not_broadcast_twice(self, monkeypatch):
        async with _create_engine() as engine:
            user_id, account_id = await _register_test_user(engine)
            await _ensure_wallet_config(engine)
            await _ensure_currency(engine, "BTC")
            await _fund_account(engine, account_id, "BTC", Decimal("1.5"))

            rpc = _CountingRPC(send_txid="broadcast-1")
            monkeypatch.setattr(
                "txwtf.core.wallet.withdrawal.get_rpc_client",
                lambda config, endpoint=None: rpc,
            )

            async with get_session(engine) as session:
                withdrawal = ExternalWithdrawal(
                    user_id=user_id,
                    account_id=account_id,
                    currency_symbol="BTC",
                    to_address="bc1qdestination",
                    amount=Decimal("0.5"),
                    network_fee=Decimal("0.0001"),
                    total_deducted=Decimal("0.5001"),
                    estimated_fee_rate=Decimal("0.0001"),
                    status=WithdrawalStatus.APPROVED,
                )
                session.add(withdrawal)
                await session.commit()
                await session.refresh(withdrawal)

                bank = Bank(session)

                # First call claims (APPROVED -> PROCESSING), debits, broadcasts.
                await process_approved_withdrawal(session, withdrawal)
                balance_after_first = await bank.balance(account_id, "BTC")

                # Second call must be a no-op: the row is now BROADCAST, so the
                # APPROVED-only claim matches zero rows.
                await process_approved_withdrawal(session, withdrawal)
                balance_after_second = await bank.balance(account_id, "BTC")

            assert withdrawal.status == WithdrawalStatus.BROADCAST
            assert rpc.send_count == 1
            assert balance_after_first == balance_after_second
            # Debited exactly once.
            assert balance_after_first == Decimal("1.5") - Decimal("0.5001")


# =============================================================================
# #43 - Unbounded-limit clamp in get_system_log  (CORE-LEVEL)
# =============================================================================


async def _seed_system_logs(engine, count: int) -> None:
    async with get_session(engine) as session:
        session.add_all(
            [
                SystemLog(event_code=1000 + i, event_desc=f"seed-{i}", user_id=None)
                for i in range(count)
            ]
        )
        await session.commit()


class TestSystemLogLimitClamp:
    """``get_system_log`` clamps its ``limit`` to ``max(1, min(limit, 1000))``.

    Locally runnable. Reverting to a raw ``.limit(limit)`` would return all
    seeded rows (huge limit) and treat a negative limit as unlimited in SQLite,
    failing both tests.
    """

    @pytest.mark.asyncio
    async def test_huge_limit_is_capped_at_1000(self):
        async with _create_engine() as engine:
            await _seed_system_logs(engine, 1005)
            async with get_session(engine) as session:
                set_session_user(session, 0)  # root: authorized for SystemLogRead
                entries, total = await get_system_log(session, limit=10_000_000)
            # More rows exist than the cap, but at most 1000 are returned.
            assert total == 1005
            assert len(entries) == 1000

    @pytest.mark.asyncio
    async def test_negative_limit_is_clamped_to_one(self):
        async with _create_engine() as engine:
            await _seed_system_logs(engine, 5)
            async with get_session(engine) as session:
                set_session_user(session, 0)
                entries, total = await get_system_log(session, limit=-100)
            # A negative limit must never mean "unlimited"; it clamps to >= 1.
            assert total == 5
            assert len(entries) == 1


# =============================================================================
# #42 - Image decompression-bomb cap  (CORE-LEVEL, storage module)
# =============================================================================


class _FakeImage:
    """Stand-in for a PIL image with attacker-controlled dimensions."""

    def __init__(self, size):
        self.size = size
        self.mode = "RGB"

    def load(self):  # pragma: no cover - reached only if the cap is missing
        return None


class TestImageDecompressionBombCap:
    """Oversized images fail closed before decode.

    Locally runnable: PIL's ``Image.open`` is monkeypatched to yield an image
    whose declared ``.size`` exceeds ``MAX_IMAGE_PIXELS``. Reverting the explicit
    dimension check in ``_open_image_safely`` would let the oversized image
    through, failing ``test_open_image_safely_rejects_oversized``.
    """

    def test_open_image_safely_rejects_oversized(self, monkeypatch):
        from txwtf.core import storage

        assert 100_000 * 100_000 > storage.MAX_IMAGE_PIXELS
        monkeypatch.setattr(
            "PIL.Image.open", lambda *a, **k: _FakeImage((100_000, 100_000))
        )
        with pytest.raises(ValueError):
            storage._open_image_safely(b"\x89PNG-not-really")

    def test_open_image_safely_accepts_small(self, monkeypatch):
        from txwtf.core import storage

        small = _FakeImage((10, 10))
        monkeypatch.setattr("PIL.Image.open", lambda *a, **k: small)
        # A within-cap image is returned unchanged (guards against a check that
        # would trivially always raise).
        assert storage._open_image_safely(b"whatever") is small

    def test_downsample_image_returns_original_on_oversized(self, monkeypatch):
        from txwtf.core import storage

        monkeypatch.setattr(
            "PIL.Image.open", lambda *a, **k: _FakeImage((100_000, 100_000))
        )
        original = b"pretend-png-bytes"
        out_bytes, out_mime, changed = storage.downsample_image(original, "image/png")
        # Fails closed: the oversized image is not decoded/re-encoded.
        assert out_bytes == original
        assert out_mime == "image/png"
        assert changed is False


# =============================================================================
# #41 - Encrypted-media upload size cap  (CORE-LEVEL, function-level)
# =============================================================================


class _FakeUpload:
    """Minimal ``UploadFile``-like object exposing an async ``read(size)``."""

    def __init__(self, data: bytes):
        self._buf = BytesIO(data)

    async def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)


class TestMediaUploadSizeCap:
    """``_read_upload_capped`` aborts once the byte cap is exceeded.

    Locally runnable: the function only needs an object with an async
    ``read(size)`` method. Reverting to an unbounded ``await file.read()`` would
    make the over-cap case return the payload instead of raising, failing
    ``test_read_upload_over_cap_raises``.
    """

    @pytest.mark.asyncio
    async def test_read_upload_over_cap_raises(self):
        from txwtf.api.media_store import _read_upload_capped

        with pytest.raises(MediaStoreError) as exc_info:
            await _read_upload_capped(_FakeUpload(b"A" * 100), max_bytes=10)
        assert exc_info.value._code == ErrorCode.MediaSizeLimitExceeded

    @pytest.mark.asyncio
    async def test_read_upload_under_cap_returns_body(self):
        from txwtf.api.media_store import _read_upload_capped

        data = b"hello world"
        out = await _read_upload_capped(_FakeUpload(data), max_bytes=1000)
        assert out == data


# =============================================================================
# #19 - update_post pre-authz  (CORE-LEVEL, social module)
# =============================================================================


class TestUpdatePostOwnershipCheck:
    """``update_post`` denies a non-owner, non-admin before any processing.

    Locally runnable. The ownership branch that raises ``PostAccessDeniedError``
    runs before content re-rendering and (in the API) before any outbound OG
    fetch. Reverting the pre-authz would let the non-owner path proceed, failing
    ``test_non_owner_cannot_update_post``.
    """

    @pytest.mark.asyncio
    async def test_non_owner_cannot_update_post(self):
        async with _create_engine() as engine:
            # Register two users; the second is a plain (non-admin) user.
            async with get_session(engine) as session:
                fake_a = gen_user()
                owner = await register_user(
                    session,
                    fake_a.username,
                    fake_a.password,
                    fake_a.password,
                    fake_a.name,
                    fake_a.email,
                    add_user_to_default_group=False,
                )
                fake_b = gen_user()
                other = await register_user(
                    session,
                    fake_b.username,
                    fake_b.password,
                    fake_b.password,
                    fake_b.name,
                    fake_b.email,
                    add_user_to_default_group=False,
                )
                owner_id, other_id = owner.id, other.id

            # Create a post owned by the owner (root-authorized session).
            async with get_session(engine) as session:
                set_session_user(session, 0)
                post = await create_post(
                    session,
                    owner_id,
                    "owner's original post",
                    emit_event=False,
                )
                post_id = post.id

            # A different, non-admin user may not update it.
            async with get_session(engine) as session:
                set_session_user(session, other_id)
                with pytest.raises(PostAccessDeniedError):
                    await update_post(
                        session,
                        post_id,
                        other_id,
                        content="hijacked",
                        emit_event=False,
                        is_admin=False,
                    )

            # The post body is untouched by the denied attempt.
            async with get_session(engine) as session:
                fresh = await session.get(Post, post_id)
                assert fresh.content == "owner's original post"

    @pytest.mark.asyncio
    async def test_owner_can_update_own_post(self):
        async with _create_engine() as engine:
            async with get_session(engine) as session:
                fake = gen_user()
                owner = await register_user(
                    session,
                    fake.username,
                    fake.password,
                    fake.password,
                    fake.name,
                    fake.email,
                    add_user_to_default_group=False,
                )
                owner_id = owner.id

            async with get_session(engine) as session:
                set_session_user(session, 0)
                post = await create_post(session, owner_id, "hello", emit_event=False)
                post_id = post.id

            # The owner passes the ownership check (root session -> authorized).
            async with get_session(engine) as session:
                set_session_user(session, 0)
                updated = await update_post(
                    session,
                    post_id,
                    owner_id,
                    show_tip_total=True,
                    emit_event=False,
                )
                assert updated.show_tip_total is True


# =============================================================================
# #23 - Mailbox alias domain restriction  (CI-ONLY: needs app + lifespan)
# =============================================================================


class _StubMiaBClient:
    """Async no-op Mail-in-a-Box client.

    Only reached if the domain check is (wrongly) skipped; keeps a reverted code
    path off the network and deterministically non-403.
    """

    def __init__(self, cfg):
        self.cfg = cfg

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get_user(self, addr):
        return None

    async def get_aliases(self):
        return []

    async def add_alias(self, addr, forwards_to, permitted_senders=None):
        return None


class TestMailboxAliasDomainRestriction:
    """Creating an alias on a domain the caller does not own is rejected (403).

    CI-ONLY: this endpoint check has no standalone core function, so it needs the
    full app (``create_app`` + ``LifespanManager(startup_timeout=30)`` +
    ``AsyncClient``) plus a configured Mail-in-a-Box. Reverting the domain-match
    guard would let the request proceed past the check (the stub MiaB client
    returns a non-403), failing this test.
    """

    @pytest.mark.asyncio
    async def test_alias_on_foreign_domain_is_forbidden(self, monkeypatch):
        from asgi_lifespan import LifespanManager
        from httpx import ASGITransport, AsyncClient

        from txwtf.api import create_app
        from txwtf.core.mailinabox import (
            MailInABoxConfig,
            save_miab_config_to_settings,
        )
        from txwtf.core.model import (
            EmailAddress,
            EmailAddressType,
            MailboxStatus,
        )

        monkeypatch.setenv("TXWTF_ENV", "test")
        app = create_app()
        try:
            async with LifespanManager(
                app, startup_timeout=30, shutdown_timeout=60
            ) as manager:
                # Keep any reverted code path off the real network.
                monkeypatch.setattr(
                    "txwtf.api.mailbox.MailInABoxClient", _StubMiaBClient
                )

                fake = gen_user()
                async with get_session(app._engine) as session:  # root
                    user = await register_user(
                        session,
                        fake.username,
                        fake.password,
                        fake.password,
                        fake.name,
                        fake.email,
                        add_user_to_default_group=True,  # grants MailAliasManageOwn
                    )
                    user_id = user.id

                    owned = EmailAddress(
                        email="owner@owned.example",
                        domain="owned.example",
                        address_type=EmailAddressType.PRIMARY,
                        owner_user_id=user_id,
                        owner_type="user",
                        status=MailboxStatus.ACTIVE,
                    )
                    session.add(owned)
                    await session.commit()
                    await session.refresh(owned)
                    account_id = owned.id

                    # Mark Mail-in-a-Box configured so the domain check is reached.
                    await save_miab_config_to_settings(
                        session,
                        MailInABoxConfig(
                            api_url="https://miab.invalid",
                            admin_email="admin@owned.example",
                            admin_password="secret",
                        ),
                    )
                    await session.commit()

                async with AsyncClient(
                    transport=ASGITransport(app=manager.app),
                    base_url="http://localhost",
                ) as ac:
                    resp = await ac.post(
                        "/user/login",
                        json={
                            "username": fake.username,
                            "password": fake.password,
                        },
                    )
                    assert resp.status_code == 200, resp.text
                    token = resp.json()["token"]

                headers = {"Authorization": f"Bearer {token}"}
                async with AsyncClient(
                    transport=ASGITransport(app=manager.app),
                    base_url="http://localhost",
                    headers=headers,
                ) as ac:
                    resp = await ac.post(
                        f"/mail/accounts/{account_id}/aliases",
                        json={"address": "evil@other.example", "forwards_to": []},
                    )

                # Alias domain (other.example) != owning mailbox domain
                # (owned.example) -> rejected.
                assert resp.status_code == 403, resp.text
                assert "domain" in resp.text.lower()
        finally:
            await app._engine.dispose()
