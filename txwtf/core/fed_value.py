"""Cross-domain value transfer & currency swaps (Federation Phase 9).

This module moves scrip/currency between federated domains **without any
domain ever writing another domain's ledger**. Value crosses a trust boundary
in two local legs joined by a signed ``Transfer`` activity:

  * On the **sender** domain the amount is escrowed out of the user's account
    into a per-peer *reserve* (nostro/correspondent) account named
    ``__fed_reserve__:<peer-domain>:<currency>``. A signed ``Transfer`` envelope
    is POSTed to the peer's ``/federation/transfer`` endpoint.
  * On the **recipient** domain the mirrored reserve (vostro) account is debited
    and the local recipient credited, idempotently keyed by the Transfer's
    globally-unique Object-ID. A signed *receipt* is returned so the sender can
    mark the transfer ``settled``.

Reserve balances live entirely in the existing :class:`txwtf.core.bank.Bank`
ledger — the ``__fed_reserve__`` accounts are a **naming convention**, not a
new table. Privileged bank operations (reserve accounts, refunds, transit and
inbound legs) run under :func:`txwtf.core.scrip._root_context`
(``__user_id = 0``) so they bypass per-user permission checks, exactly like
treasury/scrip bootstrap. The outbound escrow debits the sender's own account
and is authorized as the sender.

Currency swaps reuse published :class:`~txwtf.core.model.SwapRate` rows: when a
sender's currency is not one the recipient credits directly, a swap leg
converts it (``to_amount = from_amount * rate``) and the treasury takes a
configurable spread.

Trust scales the limits: the per-transfer ceiling and the maximum a peer's
reserve may accumulate both grow linearly with the resolved trust in the
counterparty domain (see :mod:`txwtf.core.trust`).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core import get_setting_record, set_setting
from txwtf.core.bank import Bank
from txwtf.core.codes import ErrorCode
from txwtf.core.defaults import (
    FEDERATION_RESERVE_MAX,
    FEDERATION_SWAP_DEFAULT_SPREAD,
    FEDERATION_TRANSFER_MAX_PER_TX,
    FEDERATION_TRANSFER_MIN_TRUST,
)
from txwtf.core.errors import FederationError
from txwtf.core.model import (
    FederatedPeer,
    FederatedPeerStatus,
    FederatedTransfer,
    FederatedTransferStatus,
    SwapRate,
)
from txwtf.core.scrip import _root_context
from txwtf.core import federation as fed
from txwtf.core import trust as trust

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Reserve / correspondent account convention
# ---------------------------------------------------------------------------

# Prefix for per-peer reserve (nostro/vostro) accounts. The full name is
# ``__fed_reserve__:<peer-domain>:<currency>``. A single named account holds the
# running correspondent balance for that (peer, currency) pair on both sides:
#   * On the sender domain it holds escrowed value owed to the peer (nostro).
#   * On the recipient domain it is drawn down as we credit local users (vostro).
RESERVE_ACCOUNT_PREFIX = "__fed_reserve__"

# Settings group used for admin-tunable value-transfer knobs.
FED_SETTINGS_GROUP = "federation"

# Federation activity + object type for a value transfer / its receipt.
TRANSFER_ACTIVITY = "Transfer"
TRANSFER_OBJ_TYPE = "value.transfer"
RECEIPT_ACTIVITY = "Receipt"
RECEIPT_OBJ_TYPE = "value.receipt"


# Optional injectable transport for delivering a signed Transfer to a peer.
# Signature: ``async fn(url, json_body, headers) -> dict`` returning a dict with
# at least ``ok``/``status_code``; used for in-process ASGI transports in tests.
DeliverFn = Callable[[str, Dict[str, Any], Dict[str, str]], Any]


# Module-level transport used when this domain *transits* a transfer toward a
# destination it does not host (the peer-facing ``/federation/transfer`` handler
# cannot thread a per-call ``deliver``). Production leaves this ``None`` so the
# onward hop uses signed HTTPS; tests inject an in-process ASGI transport.
_relay_transport: Optional[DeliverFn] = None


def set_relay_transport(fn: Optional[DeliverFn]) -> None:
    """Install (or clear) the transport used for onward transit-transfer hops."""
    global _relay_transport
    _relay_transport = fn


def reserve_account_name(peer_domain: str, currency: str) -> str:
    """Return the canonical reserve account name for ``(peer, currency)``."""
    return f"{RESERVE_ACCOUNT_PREFIX}:{_norm_domain(peer_domain)}:{currency.upper()}"


def _norm_domain(domain: str) -> str:
    return (domain or "").strip().lower()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Tunable settings (admin-overridable, Decimal-parsed, with defaults)
# ---------------------------------------------------------------------------


async def _fed_setting_str(session: AsyncSession, key: str, default: str) -> str:
    """Read a federation value-transfer setting as a raw string.

    Global config (not user-owned); ``check_ownership=False`` so any session may
    read it. Created lazily with the supplied default the first time it is read.
    """
    rec = await get_setting_record(
        session,
        FED_SETTINGS_GROUP,
        key,
        default=default,
        create=True,
        check_ownership=False,
    )
    return rec.val if rec is not None else default


async def _fed_setting_decimal(
    session: AsyncSession, key: str, default: str
) -> Decimal:
    raw = await _fed_setting_str(session, key, default)
    try:
        return Decimal(str(raw))
    except (InvalidOperation, TypeError):
        return Decimal(default)


async def set_fed_setting(
    session: AsyncSession, key: str, value: str, do_commit: bool = True
) -> str:
    """Set a federation value-transfer setting (admin). Runs privileged."""
    with _root_context(session):
        await set_setting(
            session, FED_SETTINGS_GROUP, key, str(value), do_commit=do_commit
        )
    return str(value)


async def get_transfer_settings(session: AsyncSession) -> Dict[str, str]:
    """Return the current value-transfer tuning knobs as a string dict."""
    return {
        "transfer_max_per_tx": await _fed_setting_str(
            session, "transfer_max_per_tx", FEDERATION_TRANSFER_MAX_PER_TX
        ),
        "reserve_max": await _fed_setting_str(
            session, "reserve_max", FEDERATION_RESERVE_MAX
        ),
        "swap_default_spread": await _fed_setting_str(
            session, "swap_default_spread", FEDERATION_SWAP_DEFAULT_SPREAD
        ),
        "transfer_min_trust": await _fed_setting_str(
            session, "transfer_min_trust", FEDERATION_TRANSFER_MIN_TRUST
        ),
    }


async def _max_per_tx(session: AsyncSession) -> Decimal:
    return await _fed_setting_decimal(
        session, "transfer_max_per_tx", FEDERATION_TRANSFER_MAX_PER_TX
    )


async def _reserve_max(session: AsyncSession) -> Decimal:
    return await _fed_setting_decimal(session, "reserve_max", FEDERATION_RESERVE_MAX)


async def _swap_default_spread(session: AsyncSession) -> Decimal:
    return await _fed_setting_decimal(
        session, "swap_default_spread", FEDERATION_SWAP_DEFAULT_SPREAD
    )


async def _min_trust(session: AsyncSession) -> Decimal:
    return await _fed_setting_decimal(
        session, "transfer_min_trust", FEDERATION_TRANSFER_MIN_TRUST
    )


# ---------------------------------------------------------------------------
# Decimal quantization
# ---------------------------------------------------------------------------

# 10 fractional digits — the federated value ledger's smallest unit.
_Q10 = Decimal("0.0000000001")


def _q10(value: Decimal) -> Decimal:
    """Quantize ``value`` to 10 fractional digits.

    Uses a private ``localcontext`` with ample precision so the result is
    independent of any global ``decimal`` context precision that other code
    (or a test suite) may have mutated. Without this, a low global precision
    would make ``quantize`` raise ``InvalidOperation`` for ordinary amounts.
    """
    with localcontext() as ctx:
        ctx.prec = 38
        return value.quantize(_Q10)


# ---------------------------------------------------------------------------
# Trust-scaled limits
# ---------------------------------------------------------------------------


async def transfer_limit_for(session: AsyncSession, peer_domain: str) -> Decimal:
    """Effective per-transfer cap for ``peer_domain`` = base * resolved_trust."""
    resolved = await trust.resolve_trust(session, peer_domain)
    base = await _max_per_tx(session)
    return _q10(base * resolved)


async def reserve_limit_for(session: AsyncSession, peer_domain: str) -> Decimal:
    """Effective reserve ceiling for ``peer_domain`` = base * resolved_trust."""
    resolved = await trust.resolve_trust(session, peer_domain)
    base = await _reserve_max(session)
    return _q10(base * resolved)


async def _ensure_min_trust(session: AsyncSession, peer_domain: str) -> Decimal:
    """Raise if ``peer_domain`` is below the value-transfer trust floor."""
    resolved = await trust.resolve_trust(session, peer_domain)
    floor = await _min_trust(session)
    if resolved < floor:
        raise FederationError(
            ErrorCode.FederationUntrustedPeer,
            f"Peer {peer_domain} below transfer trust floor " f"({resolved} < {floor})",
        )
    return resolved


# ---------------------------------------------------------------------------
# Reserve accounts (bank convention)
# ---------------------------------------------------------------------------


async def ensure_reserve_account(
    session: AsyncSession, peer_domain: str, currency: str
) -> int:
    """Return (creating if needed) the reserve account id for ``(peer, cur)``.

    Runs privileged so callers do not need bank-create permissions. The reserve
    account is allowed to carry a negative balance up to the peer's reserve
    ceiling (the correspondent overdraft), so the recipient side can credit
    local users before settlement is reconciled.
    """
    name = reserve_account_name(peer_domain, currency)
    with _root_context(session):
        bank = Bank(session)
        acct_id = await bank.account(name)
        # Allow the reserve to go negative up to the (generous) reserve ceiling
        # so vostro draw-down works before reconciliation.
        limit = await _reserve_max(session)
        try:
            await bank.allow_negative(acct_id, currency.upper(), True, limit)
        except Exception:  # noqa: BLE001 — allow_negative is best-effort here
            pass
    return acct_id


async def get_reserve_balance(
    session: AsyncSession, peer_domain: str, currency: str
) -> Decimal:
    """Return the current reserve balance for ``(peer, currency)``."""
    acct_id = await ensure_reserve_account(session, peer_domain, currency)
    with _root_context(session):
        bank = Bank(session)
        return await bank.balance(acct_id, currency.upper())


async def _user_account_id(session: AsyncSession, user_id: int) -> int:
    """Return the user's primary bank-account id (named after their username)."""
    from txwtf.core.model import User  # local import to avoid a cycle

    user = await session.get(User, user_id)
    if user is None or not user.username:
        raise FederationError(
            ErrorCode.FederationObjectUnavailable, f"Unknown user_id={user_id}"
        )
    with _root_context(session):
        bank = Bank(session)
        return await bank.account(user.username)


async def list_reserves(session: AsyncSession) -> List[Dict[str, Any]]:
    """List all reserve accounts and their balances (admin/reconciliation)."""
    from txwtf.core.model import BankAccount  # local import to avoid a cycle

    out: List[Dict[str, Any]] = []
    with _root_context(session):
        bank = Bank(session)
        result = await session.exec(
            select(BankAccount).where(
                BankAccount.name.like(f"{RESERVE_ACCOUNT_PREFIX}:%")
            )
        )
        accounts = result.all()
        for acct in accounts:
            # name form: __fed_reserve__:<peer>:<currency>
            parts = (acct.name or "").split(":")
            if len(parts) != 3:
                continue
            _, peer_domain, currency = parts
            try:
                bal = await bank.balance(acct.id, currency)
            except Exception:  # noqa: BLE001
                bal = Decimal("0")
            out.append(
                {
                    "peer_domain": peer_domain,
                    "currency": currency,
                    "account_id": acct.id,
                    "balance": str(bal),
                }
            )
    return out


# ---------------------------------------------------------------------------
# Swap rates
# ---------------------------------------------------------------------------


async def get_swap_rate(
    session: AsyncSession, from_currency: str, to_currency: str
) -> Optional[SwapRate]:
    """Return the enabled published rate for a directed currency pair, or None."""
    fc, tc = from_currency.upper(), to_currency.upper()
    if fc == tc:
        return None
    result = await session.exec(
        select(SwapRate).where(
            SwapRate.from_currency == fc,
            SwapRate.to_currency == tc,
            SwapRate.enabled == True,  # noqa: E712
        )
    )
    return result.first()


async def list_swap_rates(session: AsyncSession) -> List[SwapRate]:
    """Return all published swap-rate rows (enabled and disabled)."""
    result = await session.exec(select(SwapRate).order_by(SwapRate.from_currency))
    return list(result.all())


async def publish_swap_rate(
    session: AsyncSession,
    from_currency: str,
    to_currency: str,
    rate: Decimal,
    *,
    spread: Optional[Decimal] = None,
    enabled: bool = True,
    do_commit: bool = True,
) -> SwapRate:
    """Create or update a published swap rate for a directed currency pair."""
    fc, tc = from_currency.upper(), to_currency.upper()
    if fc == tc:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope,
            "Swap from/to currencies must differ",
        )
    if rate <= 0:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope, "Swap rate must be positive"
        )
    if spread is None:
        spread = await _swap_default_spread(session)
    result = await session.exec(
        select(SwapRate).where(SwapRate.from_currency == fc, SwapRate.to_currency == tc)
    )
    row = result.first()
    now = _utcnow()
    if row is None:
        row = SwapRate(
            from_currency=fc,
            to_currency=tc,
            rate=Decimal(str(rate)),
            spread=Decimal(str(spread)),
            enabled=enabled,
            effective_at=now,
        )
        session.add(row)
    else:
        row.rate = Decimal(str(rate))
        row.spread = Decimal(str(spread))
        row.enabled = enabled
        row.effective_at = now
        row.modified_time = now
        session.add(row)
    if do_commit:
        await session.commit()
        await session.refresh(row)
    return row


def _apply_swap(
    amount: Decimal, rate: Decimal, spread: Decimal
) -> Tuple[Decimal, Decimal]:
    """Return ``(credited_amount, treasury_fee)`` for a swap leg.

    ``gross = amount * rate``; the treasury takes ``gross * spread`` and the
    recipient is credited the remainder.
    """
    gross = _q10(amount * rate)
    fee = _q10(gross * spread)
    credited = _q10(gross - fee)
    return credited, fee


# ---------------------------------------------------------------------------
# Transfer records
# ---------------------------------------------------------------------------


async def get_transfer(
    session: AsyncSession, object_id: str
) -> Optional[FederatedTransfer]:
    result = await session.exec(
        select(FederatedTransfer).where(FederatedTransfer.object_id == object_id)
    )
    return result.first()


async def list_transfers(
    session: AsyncSession,
    *,
    direction: Optional[str] = None,
    status: Optional[str] = None,
    sender: Optional[str] = None,
    limit: int = 100,
) -> List[FederatedTransfer]:
    stmt = select(FederatedTransfer)
    if direction:
        stmt = stmt.where(FederatedTransfer.direction == direction)
    if status:
        stmt = stmt.where(FederatedTransfer.status == status)
    if sender:
        stmt = stmt.where(FederatedTransfer.sender == sender)
    stmt = stmt.order_by(FederatedTransfer.created_time.desc()).limit(limit)
    result = await session.exec(stmt)
    return list(result.all())


# ---------------------------------------------------------------------------
# Outbound: send a cross-domain transfer
# ---------------------------------------------------------------------------


async def _peer_or_raise(session: AsyncSession, domain: str) -> FederatedPeer:
    peer = await fed.get_peer(session, domain)
    if peer is None:
        raise FederationError(
            ErrorCode.FederationPeerNotFound, f"Unknown peer: {domain}"
        )
    if peer.status == FederatedPeerStatus.BLOCKED:
        raise FederationError(
            ErrorCode.FederationPeerBlocked, f"Peer is blocked: {domain}"
        )
    if peer.status != FederatedPeerStatus.ACTIVE:
        raise FederationError(
            ErrorCode.FederationPeerSuspended, f"Peer not active: {domain}"
        )
    return peer


def _split_actor(actor: str) -> Tuple[str, str]:
    """Split ``@user@domain`` (or ``user@domain``) into ``(user, domain)``."""
    a = actor.lstrip("@")
    if "@" not in a:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope,
            f"Recipient must be user@domain, got: {actor!r}",
        )
    user, domain = a.rsplit("@", 1)
    return user, _norm_domain(domain)


async def _deliver_transfer(
    peer: FederatedPeer,
    envelope: Dict[str, Any],
    headers: Dict[str, str],
    *,
    deliver: Optional[DeliverFn] = None,
) -> Dict[str, Any]:
    """POST a signed Transfer envelope to a peer's ``/federation/transfer``."""
    if not peer.federation_base_url:
        return {"ok": False, "error": "peer has no federation_base_url"}
    url = peer.federation_base_url.rstrip("/") + "/transfer"
    if deliver is not None:
        return await deliver(url, envelope, headers)
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(url, json=envelope, headers=headers)
        body: Dict[str, Any] = {}
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001
            body = {}
        return {
            "ok": resp.is_success,
            "status_code": resp.status_code,
            "body": body,
        }


async def send_transfer(
    session: AsyncSession,
    *,
    from_user_id: int,
    from_actor: str,
    to_actor: str,
    amount: Decimal,
    currency: str,
    memo: Optional[str] = None,
    deliver: Optional[DeliverFn] = None,
    do_commit: bool = True,
) -> FederatedTransfer:
    """Escrow ``amount`` and send a signed Transfer toward the recipient domain.

    Steps: validate amount → resolve the next hop toward the recipient's domain
    via the routing RIB (so a domain that is not a direct peer is still
    reachable through a correspondent) → validate trust/limits against that
    immediate counterparty → escrow into its reserve account → build+sign a
    ``Transfer`` envelope → POST it to the hop's ``/federation/transfer`` →
    record a :class:`FederatedTransfer`. On a signed receipt the transfer is
    marked ``settled``; if every ranked next hop fails the escrow is refunded
    and the transfer marked ``failed`` (multi-homed failover).
    """
    currency = currency.upper()
    if amount <= 0:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope, "Amount must be positive"
        )

    local_domain = await fed.get_local_domain(session)
    _, to_domain = _split_actor(to_actor)
    if to_domain == local_domain:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope,
            "Cross-domain transfer requires a remote recipient domain",
        )

    # Resolve the ranked next hop(s) toward the recipient's domain. For a direct
    # peer this is the peer itself; for a domain reached across the graph it is
    # the best transit correspondent (with backups for failover). Fall back to a
    # direct-peer lookup so a blocked/suspended direct peer still raises.
    from txwtf.core import fed_routing

    next_hops = await fed_routing.ranked_next_hops(session, to_domain)
    if not next_hops:
        next_hops = [await _peer_or_raise(session, to_domain)]

    # Build + sign the Transfer envelope (independent of the chosen next hop).
    object_id = fed.make_object_id(local_domain, TRANSFER_OBJ_TYPE)
    payload = {
        "sender": from_actor,
        "recipient": to_actor,
        "currency": currency,
        "amount": str(amount),
        "memo": memo,
    }
    private_key, public_pem = await fed.get_or_create_signing_key(
        session, do_commit=do_commit
    )
    key_id = fed.build_key_id(local_domain, public_pem)
    envelope = fed.build_envelope(
        object_id=object_id,
        origin=local_domain,
        activity=TRANSFER_ACTIVITY,
        obj_type=TRANSFER_OBJ_TYPE,
        actor=from_actor,
        audience=[to_actor],
        payload=payload,
    )
    signed = fed.sign_envelope(envelope, private_key, key_id)
    raw = fed._canonical_bytes(signed)
    body_digest = fed.body_sha256_hex(raw)
    headers = fed.sign_request(
        "POST", "/federation/transfer", private_key, key_id, body_sha256=body_digest
    )

    record = FederatedTransfer(
        object_id=object_id,
        direction="out",
        status=FederatedTransferStatus.PENDING,
        sender=from_actor,
        recipient=to_actor,
        sender_domain=local_domain,
        recipient_domain=to_domain,
        currency=currency,
        amount=Decimal(str(amount)),
        memo=memo,
    )
    session.add(record)
    if do_commit:
        await session.commit()
        await session.refresh(record)

    user_acct = await _user_account_id(session, from_user_id)
    last_error: Optional[str] = None
    escrowed_any = False
    all_refunded = True

    # Try each ranked next hop: validate trust/limits against that immediate
    # counterparty, escrow into its reserve, deliver, and on failure unwind the
    # escrow before failing over to the next hop.
    for hop in next_hops:
        hop_domain = _norm_domain(hop.domain)
        try:
            await _ensure_min_trust(session, hop_domain)
            cap = await transfer_limit_for(session, hop_domain)
            if amount > cap:
                raise FederationError(
                    ErrorCode.FederationTransferLimitExceeded,
                    f"Transfer {amount} {currency} exceeds per-transfer cap {cap}",
                )
            reserve_ceiling = await reserve_limit_for(session, hop_domain)
            current_reserve = await get_reserve_balance(session, hop_domain, currency)
            if current_reserve + amount > reserve_ceiling:
                raise FederationError(
                    ErrorCode.FederationReserveLimitExceeded,
                    f"Reserve for {hop_domain}/{currency} would exceed ceiling "
                    f"{reserve_ceiling}",
                )
        except FederationError as exc:
            last_error = str(getattr(exc, "_msg", exc))
            # If this is the only (direct) hop, surface the policy error as
            # before rather than silently failing over to nothing.
            if len(next_hops) == 1:
                raise
            continue

        reserve_id = await ensure_reserve_account(session, hop_domain, currency)
        # The escrow debits the sender's own account, so it is authorized as
        # the sender (the bank's own-account transfer permission), not as root.
        await Bank(session).transfer(
            user_acct, reserve_id, Decimal(str(amount)), currency
        )
        escrowed_any = True
        if do_commit:
            await session.commit()

        try:
            result = await _deliver_transfer(hop, signed, headers, deliver=deliver)
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": str(exc)}

        if result.get("ok"):
            record.status = FederatedTransferStatus.SETTLED
            record.settled_time = _utcnow()
            body = result.get("body") or {}
            record.receipt_id = body.get("receipt_id")
            if body.get("credited_currency"):
                record.credited_currency = body.get("credited_currency")
            if body.get("credited_amount"):
                try:
                    record.credited_amount = Decimal(str(body["credited_amount"]))
                except (InvalidOperation, TypeError):
                    pass
            if body.get("swap_rate"):
                try:
                    record.swap_rate = Decimal(str(body["swap_rate"]))
                except (InvalidOperation, TypeError):
                    pass
            session.add(record)
            if do_commit:
                await session.commit()
                await session.refresh(record)
            return record

        # Unwind the escrow toward this failed hop and fail over to the next.
        last_error = str(result.get("error") or result.get("status_code"))
        with _root_context(session):
            bank = Bank(session)
            try:
                await bank.transfer(
                    reserve_id, user_acct, Decimal(str(amount)), currency
                )
            except Exception as exc:  # noqa: BLE001
                all_refunded = False
                last_error = f"{last_error}; refund failed: {exc}"
        if do_commit:
            await session.commit()

    # Every ranked next hop failed. If the escrow was returned to the user the
    # transfer is ``refunded``; otherwise it is ``failed`` (funds may be stuck).
    if escrowed_any and all_refunded:
        record.status = FederatedTransferStatus.REFUNDED
    else:
        record.status = FederatedTransferStatus.FAILED
    record.error = last_error or "no route"
    session.add(record)
    if do_commit:
        await session.commit()
        await session.refresh(record)
    return record


# ---------------------------------------------------------------------------
# Inbound: receive a cross-domain transfer
# ---------------------------------------------------------------------------


async def _transit_transfer(
    session: AsyncSession,
    envelope: Dict[str, Any],
    peer: FederatedPeer,
    *,
    local_domain: str,
    sender: str,
    recipient: str,
    recipient_domain: str,
    currency: str,
    amount: Decimal,
    memo: Optional[str],
    deliver: Optional[DeliverFn] = None,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Pass an inbound transfer through this correspondent toward its home.

    This domain is on the path between the sender's domain and the recipient's
    home domain but hosts neither. It moves the value within its own ledger from
    the **upstream** peer's reserve (vostro with the peer we received from) into
    the **downstream** next-hop peer's reserve (nostro toward the hop we forward
    to) — a balanced internal transfer — then re-signs and forwards the Transfer
    envelope to the best next hop toward the recipient, failing over across
    multi-homed paths. The onward hop's receipt flows back up the synchronous
    response chain so the original sender can settle. Idempotent by Object-ID.
    """
    from txwtf.core import fed_routing
    from txwtf.core import propagation as prop

    object_id = str(envelope.get("object_id") or "")
    upstream_domain = _norm_domain(peer.domain)

    # Idempotency: a replayed transit returns the receipt we recorded before,
    # never moving value twice.
    existing = await get_transfer(session, object_id)
    if existing is not None:
        return {
            "object_id": object_id,
            "receipt_id": existing.receipt_id,
            "credited_currency": existing.credited_currency or existing.currency,
            "credited_amount": str(
                existing.credited_amount
                if existing.credited_amount is not None
                else existing.amount
            ),
            "swap_rate": (
                str(existing.swap_rate) if existing.swap_rate is not None else None
            ),
            "status": str(existing.status.value),
        }

    # Loop control: if this domain already appears in the path, it looped back.
    if prop.in_path(envelope, local_domain):
        raise FederationError(
            ErrorCode.FederationLoopDetected,
            f"Transfer {object_id} looped back to {local_domain}",
        )

    # Hop budget: forwarding must leave at least one hop.
    if prop.clamp_ttl(envelope.get("ttl", 0)) <= 0:
        raise FederationError(
            ErrorCode.FederationResourceLimitExceeded,
            f"Transfer {object_id} has no relay hops left",
        )

    # Trust + per-transfer cap gate on the upstream peer we received from.
    await _ensure_min_trust(session, upstream_domain)
    cap = await transfer_limit_for(session, upstream_domain)
    if amount > cap:
        raise FederationError(
            ErrorCode.FederationTransferLimitExceeded,
            f"Transit transfer {amount} {currency} exceeds cap {cap}",
        )

    # Rank next hops toward the recipient's home domain, excluding any domain
    # already on the path (loop-free) so we can fail over across multi-homing.
    exclude = {(d or "").lower() for d in envelope.get("path", [])}
    exclude.add(local_domain.lower())
    ranked = await fed_routing.ranked_next_hops(
        session, recipient_domain, exclude=exclude
    )
    if not ranked:
        raise FederationError(
            ErrorCode.FederationPeerNotFound,
            f"No route to {recipient_domain} to transit transfer {object_id}",
        )

    # Re-sign the envelope for the onward hop: advance routing headers (path,
    # hops, ttl) and sign with this domain's key so the next hop verifies it
    # against us (the immediate peer), while the payload passes through intact.
    advanced = prop.advance_envelope(envelope, local_domain)
    private_key, public_pem = await fed.get_or_create_signing_key(
        session, do_commit=do_commit
    )
    key_id = fed.build_key_id(local_domain, public_pem)
    signed = fed.sign_envelope(advanced, private_key, key_id)
    raw = fed._canonical_bytes(signed)
    headers = fed.sign_request(
        "POST",
        "/federation/transfer",
        private_key,
        key_id,
        body_sha256=fed.body_sha256_hex(raw),
    )

    upstream_reserve = await ensure_reserve_account(session, upstream_domain, currency)
    fn = deliver or _relay_transport

    # Try each ranked next hop: escrow into that hop's reserve, forward, and on
    # failure unwind the escrow before trying the next (multi-homed failover).
    last_error: Optional[str] = None
    for next_peer in ranked:
        next_domain = _norm_domain(next_peer.domain)
        next_reserve = await ensure_reserve_account(session, next_domain, currency)
        with _root_context(session):
            bank = Bank(session)
            await bank.transfer(
                upstream_reserve, next_reserve, Decimal(str(amount)), currency
            )
        if do_commit:
            await session.commit()
        try:
            result = await _deliver_transfer(next_peer, signed, headers, deliver=fn)
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": str(exc)}

        if result.get("ok"):
            body = result.get("body") or {}
            record = FederatedTransfer(
                object_id=object_id,
                direction="transit",
                status=FederatedTransferStatus.SETTLED,
                sender=sender,
                recipient=recipient,
                sender_domain=upstream_domain,
                recipient_domain=recipient_domain,
                currency=currency,
                amount=amount,
                memo=memo,
                receipt_id=body.get("receipt_id"),
                settled_time=_utcnow(),
            )
            if body.get("credited_currency"):
                record.credited_currency = body.get("credited_currency")
            if body.get("credited_amount"):
                try:
                    record.credited_amount = Decimal(str(body["credited_amount"]))
                except (InvalidOperation, TypeError):
                    pass
            if body.get("swap_rate"):
                try:
                    record.swap_rate = Decimal(str(body["swap_rate"]))
                except (InvalidOperation, TypeError):
                    pass
            session.add(record)
            if do_commit:
                await session.commit()
            # Relay the onward receipt back up the chain so the sender settles.
            return {
                "object_id": object_id,
                "receipt_id": body.get("receipt_id"),
                "credited_currency": body.get("credited_currency") or currency,
                "credited_amount": body.get("credited_amount") or str(amount),
                "swap_rate": body.get("swap_rate"),
                "receipt": body.get("receipt"),
                "status": FederatedTransferStatus.SETTLED.value,
            }

        # Unwind the escrow toward this failed hop and try the next one.
        last_error = str(result.get("error") or result.get("status_code"))
        with _root_context(session):
            bank = Bank(session)
            try:
                await bank.transfer(
                    next_reserve, upstream_reserve, Decimal(str(amount)), currency
                )
            except Exception:  # noqa: BLE001
                pass
        if do_commit:
            await session.commit()

    # Every next hop failed: record the failed transit and refuse.
    record = FederatedTransfer(
        object_id=object_id,
        direction="transit",
        status=FederatedTransferStatus.FAILED,
        sender=sender,
        recipient=recipient,
        sender_domain=upstream_domain,
        recipient_domain=recipient_domain,
        currency=currency,
        amount=amount,
        memo=memo,
        error=last_error,
    )
    session.add(record)
    if do_commit:
        await session.commit()
    raise FederationError(
        ErrorCode.FederationObjectUnavailable,
        f"Transit transfer {object_id} could not be delivered: {last_error}",
    )


async def receive_transfer(
    session: AsyncSession,
    envelope: Dict[str, Any],
    peer: FederatedPeer,
    *,
    deliver: Optional[DeliverFn] = None,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Credit a local recipient from a verified inbound Transfer envelope.

    Idempotent by the Transfer's Object-ID: a replayed Transfer returns the
    original receipt without double-crediting. Applies a currency swap when the
    sender's currency is not credited directly but a published rate exists.
    Returns a receipt dict ``{object_id, receipt_id, credited_currency,
    credited_amount, swap_rate}``.

    If the recipient is **not** local to this domain, this domain acts as a
    correspondent **transit relay**: the value passes through our reserves
    (upstream vostro → downstream nostro, balanced within our own ledger) and a
    re-signed Transfer is forwarded to the next hop toward the recipient's home
    domain, with failover across multi-homed paths.
    """
    object_id = envelope.get("object_id")
    if not object_id:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope, "Transfer missing object_id"
        )

    # Idempotency: if we already processed this transfer, return its receipt.
    existing = await get_transfer(session, object_id)
    if existing is not None:
        return {
            "object_id": object_id,
            "receipt_id": existing.receipt_id,
            "credited_currency": existing.credited_currency or existing.currency,
            "credited_amount": str(
                existing.credited_amount
                if existing.credited_amount is not None
                else existing.amount
            ),
            "swap_rate": (
                str(existing.swap_rate) if existing.swap_rate is not None else None
            ),
            "status": str(existing.status.value),
        }

    payload = envelope.get("payload") or {}
    sender = payload.get("sender") or envelope.get("actor") or ""
    recipient = payload.get("recipient") or ""
    currency = str(payload.get("currency") or "").upper()
    memo = payload.get("memo")
    try:
        amount = Decimal(str(payload.get("amount")))
    except (InvalidOperation, TypeError):
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope, "Transfer has invalid amount"
        )
    if amount <= 0 or not currency or not recipient:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope, "Transfer payload is incomplete"
        )

    # Origin binding (financial impact): the transfer's ``sender`` is
    # payload-controlled, so bind its domain to the envelope origin and bind that
    # origin to the peer we actually authenticated — directly, or via a valid
    # relay path — before any credit is applied. Reject a spoofed sender.
    origin = _norm_domain(str(envelope.get("origin") or ""))
    _sender_user, sender_dom = _split_actor(sender) if sender else ("", "")
    if not origin or sender_dom != origin:
        raise FederationError(
            ErrorCode.FederationAuthorityViolation,
            f"Transfer sender {sender!r} is not from the envelope origin "
            f"{origin or '<unset>'}",
        )
    await fed.check_origin_authority(
        session, envelope, verified_peer_domain=_norm_domain(peer.domain)
    )

    local_domain = await fed.get_local_domain(session)
    recipient_user, recipient_domain = _split_actor(recipient)
    if recipient_domain != local_domain:
        # We are not the recipient's home domain: transit the value onward
        # across the graph (correspondent pass-through), rather than rejecting.
        return await _transit_transfer(
            session,
            envelope,
            peer,
            local_domain=local_domain,
            sender=sender,
            recipient=recipient,
            recipient_domain=recipient_domain,
            currency=currency,
            amount=amount,
            memo=memo,
            deliver=deliver,
            do_commit=do_commit,
        )
    sender_domain = _norm_domain(peer.domain)

    # Trust floor for accepting value from this peer.
    await _ensure_min_trust(session, sender_domain)

    # Trust-scaled per-transfer cap on the receiving side too.
    cap = await transfer_limit_for(session, sender_domain)
    if amount > cap:
        raise FederationError(
            ErrorCode.FederationTransferLimitExceeded,
            f"Inbound transfer {amount} {currency} exceeds cap {cap}",
        )

    # Resolve the local recipient user.
    from txwtf.core.model import User  # local import to avoid a cycle

    result = await session.exec(select(User).where(User.username == recipient_user))
    user = result.first()
    if user is None:
        raise FederationError(
            ErrorCode.FederationObjectUnavailable,
            f"Unknown local recipient: {recipient_user}",
        )

    # Determine the credited currency (direct, or via a published swap).
    credited_currency = currency
    credited_amount = amount
    swap_rate_used: Optional[Decimal] = None
    rate_row: Optional[SwapRate] = None
    supported = await supported_currencies(session)
    if supported and currency not in supported:
        # Try to swap into a supported currency.
        rate_row = await _first_swap_into_supported(session, currency, supported)
        if rate_row is None:
            raise FederationError(
                ErrorCode.FederationCurrencyUnsupported,
                f"Currency {currency} not supported and no swap rate available",
            )
        credited_currency = rate_row.to_currency
        credited_amount, _fee = _apply_swap(amount, rate_row.rate, rate_row.spread)
        swap_rate_used = rate_row.rate

    # Credit the recipient from the peer reserve (vostro). The reserve is
    # allowed to run negative (correspondent overdraft) until reconciliation.
    reserve_id = await ensure_reserve_account(session, sender_domain, credited_currency)
    user_acct = await _user_account_id(session, user.id)
    with _root_context(session):
        bank = Bank(session)
        await bank.transfer(
            reserve_id, user_acct, Decimal(str(credited_amount)), credited_currency
        )
        # If a swap ran, move the treasury spread from the reserve to treasury.
        if swap_rate_used is not None:
            _c, fee = _apply_swap(amount, swap_rate_used, rate_row.spread)
            if fee > 0:
                from txwtf.core.scrip import _treasury_account_id

                treasury_id = await _treasury_account_id(session)
                try:
                    await bank.transfer(reserve_id, treasury_id, fee, credited_currency)
                except Exception:  # noqa: BLE001 — spread capture is best-effort
                    pass

    # Emit a signed receipt so the sender can settle.
    receipt_id = fed.make_object_id(local_domain, RECEIPT_OBJ_TYPE)
    private_key, public_pem = await fed.get_or_create_signing_key(
        session, do_commit=do_commit
    )
    key_id = fed.build_key_id(local_domain, public_pem)
    receipt_env = fed.build_envelope(
        object_id=receipt_id,
        origin=local_domain,
        activity=RECEIPT_ACTIVITY,
        obj_type=RECEIPT_OBJ_TYPE,
        actor=recipient,
        audience=[sender],
        payload={
            "transfer_object_id": object_id,
            "credited_currency": credited_currency,
            "credited_amount": str(credited_amount),
            "swap_rate": str(swap_rate_used) if swap_rate_used is not None else None,
        },
        ref=object_id,
    )
    signed_receipt = fed.sign_envelope(receipt_env, private_key, key_id)

    record = FederatedTransfer(
        object_id=object_id,
        direction="in",
        status=FederatedTransferStatus.RECEIVED,
        sender=sender,
        recipient=recipient,
        sender_domain=sender_domain,
        recipient_domain=local_domain,
        currency=currency,
        amount=amount,
        credited_currency=credited_currency,
        credited_amount=credited_amount,
        swap_rate=swap_rate_used,
        memo=memo,
        receipt_id=receipt_id,
        settled_time=_utcnow(),
    )
    session.add(record)
    if do_commit:
        await session.commit()
        await session.refresh(record)

    return {
        "object_id": object_id,
        "receipt_id": receipt_id,
        "credited_currency": credited_currency,
        "credited_amount": str(credited_amount),
        "swap_rate": str(swap_rate_used) if swap_rate_used is not None else None,
        "receipt": signed_receipt,
        "status": FederatedTransferStatus.RECEIVED.value,
    }


# ---------------------------------------------------------------------------
# Supported-currency policy
# ---------------------------------------------------------------------------


async def supported_currencies(session: AsyncSession) -> List[str]:
    """Return the list of currencies this domain credits directly on receipt.

    An empty list means "accept any currency" (no restriction). Stored as a
    comma-separated federation setting.
    """
    raw = await _fed_setting_str(session, "supported_currencies", "")
    return [c.strip().upper() for c in raw.split(",") if c.strip()]


async def set_supported_currencies(
    session: AsyncSession, currencies: List[str], do_commit: bool = True
) -> List[str]:
    cleaned = [c.strip().upper() for c in currencies if c.strip()]
    await set_fed_setting(
        session, "supported_currencies", ",".join(cleaned), do_commit=do_commit
    )
    return cleaned


async def _first_swap_into_supported(
    session: AsyncSession, from_currency: str, supported: List[str]
) -> Optional[SwapRate]:
    """Find an enabled swap rate from ``from_currency`` into any supported one."""
    for tc in supported:
        row = await get_swap_rate(session, from_currency, tc)
        if row is not None:
            return row
    return None


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------


async def reconcile_reserves(session: AsyncSession) -> List[Dict[str, Any]]:
    """Summarize reserve balances vs. recorded settled transfers per peer.

    Read-only: returns per-(peer, currency) the reserve balance and the net of
    settled outbound (escrowed) minus received (credited) transfers, so an
    operator/leader can spot drift. Actual netting settlement is a follow-up.
    """
    reserves = await list_reserves(session)
    out: List[Dict[str, Any]] = []
    for r in reserves:
        peer_domain = r["peer_domain"]
        currency = r["currency"]
        # Net escrowed out to this peer (settled/pending outbound).
        result = await session.exec(
            select(FederatedTransfer).where(
                FederatedTransfer.recipient_domain == peer_domain,
                FederatedTransfer.currency == currency,
                FederatedTransfer.direction == "out",
            )
        )
        outbound = list(result.all())
        result = await session.exec(
            select(FederatedTransfer).where(
                FederatedTransfer.sender_domain == peer_domain,
                FederatedTransfer.direction == "in",
            )
        )
        inbound = list(result.all())
        escrowed = sum(
            (
                t.amount
                for t in outbound
                if t.status
                in (
                    FederatedTransferStatus.SETTLED,
                    FederatedTransferStatus.PENDING,
                )
            ),
            Decimal("0"),
        )
        credited = sum(
            (
                (t.credited_amount or Decimal("0"))
                for t in inbound
                if (t.credited_currency or t.currency) == currency
            ),
            Decimal("0"),
        )
        out.append(
            {
                "peer_domain": peer_domain,
                "currency": currency,
                "reserve_balance": r["balance"],
                "escrowed_out": str(escrowed),
                "credited_in": str(credited),
                "net": str(escrowed - credited),
            }
        )
    return out
