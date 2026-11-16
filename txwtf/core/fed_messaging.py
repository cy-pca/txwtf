"""Federated network messaging (Federation Phase 10).

Turns *accepted* inbound federation activities that target **local** users into
local notifications, and governs the cross-domain flood with three controls:

* **Coalescing** — high-frequency, low-value network events (price ticks,
  swap-rate updates, market updates) from the same peer collapse into a single
  delivered event within a short window instead of notifying repeatedly.
* **Per-peer rate limiting** — each peer may deliver at most a trust-scaled
  number of activities per sliding window; excess is subject to shedding.
* **Backpressure / shedding** — once a peer saturates its window, low-priority
  activities from low-trust peers are dropped first, while high-priority or
  high-trust traffic is still admitted (best effort).

All limits are **admin-tunable resource limits** read from the ``federation``
settings group (see :mod:`txwtf.core.defaults`).

Rate/coalesce state is per-process (single node). True cluster-wide fan-out and
shared counters land with the Phase 1 Redis event bus; until then each app node
enforces these limits locally, which is safe (each node under-counts, never
over-admits globally beyond ``nodes * limit``).
"""

from __future__ import annotations

import logging
import math
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core import get_setting_record, set_setting
from txwtf.core.defaults import (
    FEDERATION_MSG_COALESCE_WINDOW_SECONDS,
    FEDERATION_MSG_RATE_MAX_PER_WINDOW,
    FEDERATION_MSG_RATE_WINDOW_SECONDS,
    FEDERATION_MSG_SHED_PRIORITY_MAX,
    FEDERATION_MSG_SHED_TRUST_THRESHOLD,
)
from txwtf.core.model import NotificationType
from txwtf.core.scrip import _root_context
from txwtf.core import federation as fed

logger = logging.getLogger(__name__)


# Settings group shared with the rest of the federation subsystem.
FED_SETTINGS_GROUP = "federation"


# ---------------------------------------------------------------------------
# Activity classification
# ---------------------------------------------------------------------------

# Map a normalized (lower-case) federation activity verb to the local
# notification type it raises and its delivery priority (0=lowest..9=highest).
_ACTIVITY_MAP: Dict[str, Tuple[NotificationType, int]] = {
    "mention": (NotificationType.FEDERATED_MENTION, 5),
    "reply": (NotificationType.FEDERATED_REPLY, 5),
    "like": (NotificationType.FEDERATED_REACTION, 2),
    "react": (NotificationType.FEDERATED_REACTION, 2),
    "reaction": (NotificationType.FEDERATED_REACTION, 2),
    "announce": (NotificationType.FEDERATED_ACTIVITY, 3),
    "repost": (NotificationType.FEDERATED_ACTIVITY, 3),
    "follow": (NotificationType.FEDERATED_FOLLOW, 4),
    "directmessage": (NotificationType.FEDERATED_DIRECT_MESSAGE, 7),
    "message": (NotificationType.FEDERATED_DIRECT_MESSAGE, 7),
    "dm": (NotificationType.FEDERATED_DIRECT_MESSAGE, 7),
    "transfer": (NotificationType.FEDERATED_TRANSFER_RECEIVED, 8),
}

# High-frequency, low-value network events: coalesced, never per-user notified.
HIGH_FREQUENCY_ACTIVITIES = {
    "priceupdate",
    "pricetick",
    "swaprateupdate",
    "marketupdate",
    "ticker",
}

# Priority assigned to a targeted activity we do not otherwise recognize.
_DEFAULT_PRIORITY = 3


def _norm(value: Optional[str]) -> str:
    return (value or "").strip().lower()


def classify(activity: Optional[str]) -> Dict[str, Any]:
    """Classify a federation activity verb for messaging.

    Returns ``{"notification_type", "priority", "high_frequency"}``. Unknown
    but targeted activities map to the generic ``FEDERATED_ACTIVITY`` type.
    """
    a = _norm(activity)
    if a in HIGH_FREQUENCY_ACTIVITIES:
        return {
            "notification_type": None,
            "priority": 0,
            "high_frequency": True,
        }
    ntype, priority = _ACTIVITY_MAP.get(
        a, (NotificationType.FEDERATED_ACTIVITY, _DEFAULT_PRIORITY)
    )
    return {
        "notification_type": ntype,
        "priority": priority,
        "high_frequency": False,
    }


# ---------------------------------------------------------------------------
# Local-recipient extraction
# ---------------------------------------------------------------------------


def _add_local_user(addr: Optional[str], local_domain: str, out: List[str]) -> None:
    a = (addr or "").strip().lstrip("@")
    if "@" not in a:
        return
    user, domain = a.rsplit("@", 1)
    if domain.strip().lower() == (local_domain or "").strip().lower() and user:
        if user not in out:
            out.append(user)


def extract_local_recipients(envelope: Dict[str, Any], local_domain: str) -> List[str]:
    """Return local usernames targeted by an envelope (audience + payload).

    Looks at the envelope ``audience`` list and, in the ``payload``, the
    ``recipient`` field and any ``mentions`` list — collecting the local-part of
    every ``@user@<local_domain>`` address (deduplicated, order-preserving).
    """
    out: List[str] = []
    for addr in envelope.get("audience") or []:
        _add_local_user(addr, local_domain, out)
    payload = envelope.get("payload") or {}
    if isinstance(payload, dict):
        _add_local_user(payload.get("recipient"), local_domain, out)
        for m in payload.get("mentions") or []:
            _add_local_user(m, local_domain, out)
    return out


# ---------------------------------------------------------------------------
# Admin-tunable resource limits
# ---------------------------------------------------------------------------


async def _setting_str(session: AsyncSession, key: str, default: str) -> str:
    rec = await get_setting_record(
        session,
        FED_SETTINGS_GROUP,
        key,
        default=default,
        create=True,
        check_ownership=False,
    )
    return rec.val if rec is not None else default


async def _setting_int(session: AsyncSession, key: str, default: int) -> int:
    raw = await _setting_str(session, key, str(default))
    try:
        return int(str(raw))
    except (ValueError, TypeError):
        return default


async def _setting_decimal(session: AsyncSession, key: str, default: str) -> Decimal:
    raw = await _setting_str(session, key, default)
    try:
        return Decimal(str(raw))
    except (InvalidOperation, TypeError):
        return Decimal(default)


async def set_messaging_setting(
    session: AsyncSession, key: str, value: str, do_commit: bool = True
) -> str:
    """Set a messaging resource-limit knob (admin). Runs privileged."""
    with _root_context(session):
        await set_setting(
            session, FED_SETTINGS_GROUP, key, str(value), do_commit=do_commit
        )
    return str(value)


async def get_messaging_settings(session: AsyncSession) -> Dict[str, str]:
    """Return the current network-messaging tuning knobs as a string dict."""
    return {
        "rate_window_seconds": await _setting_str(
            session,
            "msg_rate_window_seconds",
            str(FEDERATION_MSG_RATE_WINDOW_SECONDS),
        ),
        "rate_max_per_window": await _setting_str(
            session,
            "msg_rate_max_per_window",
            str(FEDERATION_MSG_RATE_MAX_PER_WINDOW),
        ),
        "coalesce_window_seconds": await _setting_str(
            session,
            "msg_coalesce_window_seconds",
            str(FEDERATION_MSG_COALESCE_WINDOW_SECONDS),
        ),
        "shed_trust_threshold": await _setting_str(
            session,
            "msg_shed_trust_threshold",
            FEDERATION_MSG_SHED_TRUST_THRESHOLD,
        ),
        "shed_priority_max": await _setting_str(
            session,
            "msg_shed_priority_max",
            str(FEDERATION_MSG_SHED_PRIORITY_MAX),
        ),
    }


# ---------------------------------------------------------------------------
# Per-process rate + coalesce state (single node; see module docstring)
# ---------------------------------------------------------------------------

# peer_domain -> list of admission timestamps within the current window.
_RATE_STATE: Dict[str, List[float]] = {}
# (peer_domain, activity) -> last delivery timestamp for coalescing.
_COALESCE_STATE: Dict[Tuple[str, str], float] = {}


def reset_state() -> None:
    """Clear the per-process rate/coalesce state (tests)."""
    _RATE_STATE.clear()
    _COALESCE_STATE.clear()


def _now() -> float:
    return time.monotonic()


async def _rate_allowance(session: AsyncSession, trust: float) -> int:
    base = await _setting_int(
        session, "msg_rate_max_per_window", FEDERATION_MSG_RATE_MAX_PER_WINDOW
    )
    # Scale with trust but keep a floor so a barely-trusted peer still gets a
    # small allowance rather than zero.
    scaled = math.ceil(base * max(trust, 0.1))
    return max(scaled, 1)


async def _rate_prune(session: AsyncSession, peer_domain: str) -> List[float]:
    window = await _setting_int(
        session, "msg_rate_window_seconds", FEDERATION_MSG_RATE_WINDOW_SECONDS
    )
    cutoff = _now() - window
    stamps = _RATE_STATE.setdefault(peer_domain, [])
    stamps[:] = [t for t in stamps if t >= cutoff]
    return stamps


async def _coalesce_suppress(
    session: AsyncSession, peer_domain: str, activity: str
) -> bool:
    """Return True if this high-frequency event should be coalesced away."""
    window = await _setting_int(
        session,
        "msg_coalesce_window_seconds",
        FEDERATION_MSG_COALESCE_WINDOW_SECONDS,
    )
    now = _now()
    key = (peer_domain, activity)
    last = _COALESCE_STATE.get(key)
    if last is not None and (now - last) < window:
        return True
    _COALESCE_STATE[key] = now
    return False


async def _should_shed(session: AsyncSession, trust: float, priority: int) -> bool:
    threshold = await _setting_decimal(
        session, "msg_shed_trust_threshold", FEDERATION_MSG_SHED_TRUST_THRESHOLD
    )
    pmax = await _setting_int(
        session, "msg_shed_priority_max", FEDERATION_MSG_SHED_PRIORITY_MAX
    )
    return Decimal(str(trust)) < threshold and priority <= pmax


async def admit(
    session: AsyncSession, peer_domain: str, trust: float, priority: int
) -> Dict[str, Any]:
    """Admission decision for one inbound activity under backpressure.

    Within the per-peer rate window the event is admitted. Once the window is
    saturated, low-priority events from low-trust peers are shed; higher
    priority / higher trust traffic is still admitted best-effort.
    """
    stamps = await _rate_prune(session, peer_domain)
    allowance = await _rate_allowance(session, trust)
    if len(stamps) < allowance:
        stamps.append(_now())
        return {"admit": True, "reason": "ok"}
    # Saturated → shed low-priority/low-trust first.
    if await _should_shed(session, trust, priority):
        return {"admit": False, "reason": "shed"}
    stamps.append(_now())
    return {"admit": True, "reason": "over_budget_admit"}


# ---------------------------------------------------------------------------
# Notification rendering
# ---------------------------------------------------------------------------


def _actor_label(envelope: Dict[str, Any], peer_domain: str) -> str:
    actor = envelope.get("actor")
    if isinstance(actor, str) and actor:
        return actor if actor.startswith("@") else f"@{actor}"
    return f"@someone@{peer_domain}"


def _render_message(
    ntype: NotificationType, envelope: Dict[str, Any], peer_domain: str
) -> str:
    who = _actor_label(envelope, peer_domain)
    if ntype == NotificationType.FEDERATED_MENTION:
        return f"{who} mentioned you"
    if ntype == NotificationType.FEDERATED_REPLY:
        return f"{who} replied to you"
    if ntype == NotificationType.FEDERATED_REACTION:
        return f"{who} reacted to your content"
    if ntype == NotificationType.FEDERATED_FOLLOW:
        return f"{who} followed you"
    if ntype == NotificationType.FEDERATED_DIRECT_MESSAGE:
        return f"{who} sent you a message"
    if ntype == NotificationType.FEDERATED_TRANSFER_RECEIVED:
        payload = envelope.get("payload") or {}
        amount = payload.get("amount")
        currency = payload.get("currency")
        if amount and currency:
            return f"{who} sent you {amount} {currency}"
        return f"{who} sent you a transfer"
    return f"{who} sent you a federated activity"


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


async def process_network_message(
    session: AsyncSession,
    envelope: Dict[str, Any],
    peer: Any,
    *,
    local_domain: Optional[str] = None,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Raise local notifications for an accepted inbound activity.

    Applies coalescing (high-frequency events), per-peer rate limiting, and
    trust/priority shedding. Returns a summary dict with ``activity``,
    ``targeted`` (count of local recipients), ``notified`` (list of user ids),
    ``coalesced`` and ``shed`` flags.
    """
    activity = _norm(envelope.get("activity"))
    cls = classify(activity)
    result: Dict[str, Any] = {
        "activity": activity,
        "targeted": 0,
        "notified": [],
        "coalesced": False,
        "shed": False,
    }

    peer_domain = _norm(getattr(peer, "domain", ""))

    # High-frequency network events: coalesce, never per-user notify.
    if cls["high_frequency"]:
        result["coalesced"] = await _coalesce_suppress(session, peer_domain, activity)
        return result

    if local_domain is None:
        local_domain = await fed.get_local_domain(session)

    recipients = extract_local_recipients(envelope, local_domain)
    result["targeted"] = len(recipients)
    if not recipients:
        return result

    trust = float(getattr(peer, "effective_trust", 0) or 0)
    decision = await admit(session, peer_domain, trust, cls["priority"])
    if not decision["admit"]:
        result["shed"] = True
        return result

    from txwtf.core.model import User  # local import to avoid a cycle
    from txwtf.core.notification import create_notification

    ntype: NotificationType = cls["notification_type"]
    object_id = envelope.get("object_id")
    origin = envelope.get("origin") or peer_domain
    for username in recipients:
        row = (
            await session.exec(select(User).where(User.username == username))
        ).first()
        if row is None:
            continue
        message = _render_message(ntype, envelope, peer_domain)
        await create_notification(
            session,
            user_id=row.id,
            notification_type=ntype,
            message=message,
            related_type="federation",
            extra_data={
                "object_id": object_id,
                "origin": origin,
                "actor": envelope.get("actor"),
                "peer_domain": peer_domain,
                "activity": activity,
            },
        )
        result["notified"].append(row.id)

    if do_commit:
        await session.commit()
    return result
