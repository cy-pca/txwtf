"""Calls: ringing, answering and ending (C1c of docs/roadmap/CALLS_AND_GUESTS.md).

A call belongs to a conversation. ``POST /calls`` makes one and rings the
conversation's other members on every device, over ``/ws/events``; each member
accepts, declines or lets it ring out. A member who accepts gets a call token
(:mod:`txwtf.core.call_tokens`) for the relay beside this instance, which
routes the media; TX.WTF never sees it.

The rows are the truth: every state change is written before its event is
sent, and the sweep (:func:`sweep`, every 5 seconds on any worker) ends what
nobody answered.

States:

- ``Call``: ``ringing`` until someone other than the caller accepts, then
  ``active``, then ``ended`` with a reason: ``hangup`` (fewer than two members
  left), ``no_answer`` (nobody accepted in time), ``declined`` (everyone rung
  declined) or ``failed``.
- ``CallMember``: the caller is ``accepted`` from the start. Others are
  ``ringing``, then ``accepted``, ``declined`` or ``missed``, and ``left``
  after accepting. A member already in another live call is ``busy`` and one
  the check refuses is ``refused``; neither is rung, and neither hears of the
  call.

Events (``EventCategory.CALL``), each on the member's own
``events.user.<id>`` with ``target_user_ids`` that member, so every device of
the member gets it:

- ``call.ringing`` to each member rung, with ``blocked_present`` when that
  member has blocked someone in the call or rung for it;
- ``call.updated`` to the members who know of the call, on any change. One
  that adds a member (a late join, rung again or accepting straight away)
  carries each recipient's own ``blocked_present``: whether that recipient
  has blocked someone in the call or rung for it, the newcomer included, so
  the newcomer and whoever blocked them are both told (a warning, never a
  refusal). Other updates leave it out;
- ``call.answered_elsewhere`` to a member's devices once one of them has
  accepted or declined;
- ``call.ended`` with its reason.
"""

import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from sqlalchemy import or_
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.codes import ErrorCode
from txwtf.core.errors import TXWTFError
from txwtf.core.model import (  # noqa: F401 -- CallState for the API
    Call,
    CallMember,
    CallMemberState,
    CallState,
    Conversation,
    ConversationParticipant,
    User,
    UserBlock,
)

logger = logging.getLogger(__name__)

SETTINGS_GROUP = "calls"

DEFAULT_ENABLED = True
DEFAULT_ALLOW_ANONYMOUS = True
DEFAULT_MAX_MEMBERS = 8
DEFAULT_RING_SECONDS = 45
DEFAULT_HISTORY_DAYS = 90

END_HANGUP = "hangup"
END_NO_ANSWER = "no_answer"
END_DECLINED = "declined"
END_FAILED = "failed"

#: Members who know of the call: everyone rung, and the caller.
_KNOWN = (
    CallMemberState.RINGING.value,
    CallMemberState.ACCEPTED.value,
    CallMemberState.DECLINED.value,
    CallMemberState.MISSED.value,
    CallMemberState.LEFT.value,
)

_ID_BYTES = 16  # 22 base64url characters


class CallError(TXWTFError):
    """A call that can't be made, joined or changed."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def new_call_id() -> str:
    return secrets.token_urlsafe(_ID_BYTES)[:22]


# ---------------------------------------------------------------------------
# Settings (the admin route that sets them is C1d's)
# ---------------------------------------------------------------------------


async def _setting(session: AsyncSession, key: str) -> Optional[str]:
    from txwtf.core import get_setting
    from txwtf.core.errors import SettingsError

    try:
        return await get_setting(session, SETTINGS_GROUP, key, check_ownership=False)
    except SettingsError:
        return None


def _bool(raw: Optional[str], default: bool) -> bool:
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _int(raw: Optional[str], default: int, low: int, high: int) -> int:
    try:
        return min(high, max(low, int(str(raw).strip())))
    except (TypeError, ValueError):
        return default


async def call_settings(session: AsyncSession) -> Dict[str, Any]:
    """The ``calls.*`` settings in force. Calls are off while
    ``calls.relay_url`` is unset."""
    relay_url = (await _setting(session, "relay_url") or "").strip() or None
    return {
        "enabled": _bool(await _setting(session, "enabled"), DEFAULT_ENABLED)
        and relay_url is not None,
        "allow_anonymous": _bool(
            await _setting(session, "allow_anonymous"), DEFAULT_ALLOW_ANONYMOUS
        ),
        "relay_url": relay_url,
        "max_members": _int(
            await _setting(session, "max_members"), DEFAULT_MAX_MEMBERS, 2, 8
        ),
        "ring_seconds": _int(
            await _setting(session, "ring_seconds"), DEFAULT_RING_SECONDS, 5, 600
        ),
        "history_days": _int(
            await _setting(session, "history_days"), DEFAULT_HISTORY_DAYS, 1, 3650
        ),
    }


# The admin view of calls.* and guests.* (C1d). guests.salt is a secret and is
# never shown or set here.
_ADMIN_FIELDS = {
    # name: (group, key, kind, low, high)
    "calls.enabled": ("calls", "enabled", bool, None, None),
    "calls.allow_anonymous": ("calls", "allow_anonymous", bool, None, None),
    "calls.max_members": ("calls", "max_members", int, 2, 8),
    "calls.ring_seconds": ("calls", "ring_seconds", int, 5, 600),
    "calls.relay_url": ("calls", "relay_url", str, None, None),
    "calls.history_days": ("calls", "history_days", int, 1, 3650),
    "guests.enabled": ("guests", "enabled", bool, None, None),
    "guests.offer_merge_on_signin": (
        "guests",
        "offer_merge_on_signin",
        bool,
        None,
        None,
    ),
    "guests.idle_days": ("guests", "idle_days", int, 1, 3650),
}


async def admin_settings(session: AsyncSession) -> Dict[str, Any]:
    """Every ``calls.*`` and ``guests.*`` setting, as stored or defaulted.

    ``calls.enabled`` here is the switch itself; calls are on only when it is
    and ``calls.relay_url`` is set (:func:`call_settings`).
    """
    from txwtf.core import guests

    settings = await call_settings(session)
    return {
        "calls.enabled": _bool(await _setting(session, "enabled"), DEFAULT_ENABLED),
        "calls.allow_anonymous": settings["allow_anonymous"],
        "calls.max_members": settings["max_members"],
        "calls.ring_seconds": settings["ring_seconds"],
        "calls.relay_url": settings["relay_url"],
        "calls.history_days": settings["history_days"],
        "guests.enabled": await guests.guests_enabled(session),
        "guests.offer_merge_on_signin": await guests.offer_merge_on_signin(session),
        "guests.idle_days": await guests.idle_days(session),
    }


async def set_admin_settings(
    session: AsyncSession, changes: Dict[str, Any]
) -> Dict[str, Any]:
    """Store the given settings (any subset). ValueError for an unknown name
    or a value out of range; nothing is stored then."""
    from urllib.parse import urlparse

    from txwtf.core import set_setting
    from txwtf.core.content_retention import _as_root

    staged = []
    for name, value in changes.items():
        if name not in _ADMIN_FIELDS:
            raise ValueError("unknown setting: {}".format(name))
        group, key, kind, low, high = _ADMIN_FIELDS[name]
        if kind is bool:
            if not isinstance(value, bool):
                raise ValueError("{} must be true or false".format(name))
            stored = "true" if value else "false"
        elif kind is int:
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError("{} must be a whole number".format(name))
            if not low <= value <= high:
                raise ValueError("{} must be {} to {}".format(name, low, high))
            stored = str(value)
        else:
            stored = (value or "").strip()
            if stored:
                parsed = urlparse(stored)
                if parsed.scheme not in ("ws", "wss") or not parsed.netloc:
                    raise ValueError("{} must be a ws:// or wss:// URL".format(name))
        staged.append((group, key, stored))
    with _as_root(session):
        for group, key, stored in staged:
            await set_setting(session, group, key, stored)
    return await admin_settings(session)


async def prune_history(session: AsyncSession, now: Optional[datetime] = None) -> int:
    """Delete ended calls older than ``calls.history_days``, with their
    members. Returns how many calls."""
    from sqlalchemy import delete as sa_delete

    now = now or _now()
    days = (await call_settings(session))["history_days"]
    cutoff = now - timedelta(days=days)
    ids = list(
        (
            await session.exec(
                select(Call.id).where(
                    Call.state == CallState.ENDED.value, Call.created_at < cutoff
                )
            )
        ).all()
    )
    if not ids:
        return 0
    await session.exec(sa_delete(CallMember).where(col(CallMember.call_id).in_(ids)))
    await session.exec(sa_delete(Call).where(col(Call.id).in_(ids)))
    await session.commit()
    return len(ids)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


async def get_call(session: AsyncSession, call_id: str) -> Optional[Call]:
    return await session.get(Call, call_id)


async def members_of(session: AsyncSession, call_id: str) -> List[CallMember]:
    # populate_existing: under a call's lock, rows another transaction just
    # changed must be read fresh, not from this session's identity map.
    return list(
        (
            await session.exec(
                select(CallMember)
                .where(CallMember.call_id == call_id)
                .order_by(CallMember.id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )


async def member(
    session: AsyncSession, call_id: str, user_id: int
) -> Optional[CallMember]:
    return (
        await session.exec(
            select(CallMember)
            .where(CallMember.call_id == call_id, CallMember.user_id == user_id)
            .execution_options(populate_existing=True)
        )
    ).first()


async def lock_call(session: AsyncSession, call_id: str) -> Optional[Call]:
    """Read a call fresh and hold its row lock (``SELECT ... FOR UPDATE``)
    until this transaction ends. Every change to a call and its members
    happens under it, so concurrent accepts can't overfill a call and an
    accept can't revive a call the sweep just ended. (SQLite, which has no row
    locks, serializes writers instead.)

    Read every setting before taking it: reading a setting commits, which
    would release the lock.
    """
    await _fresh_transaction(session, "lock_call")
    return (
        await session.exec(
            select(Call)
            .where(Call.id == call_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).first()


async def _fresh_transaction(session: AsyncSession, caller: str) -> None:
    """End this session's read-only transaction, so that a lock taken next is
    the first statement of a new one.

    Under MySQL's REPEATABLE READ a transaction's plain reads come from a
    snapshot taken at its first plain read. Had it read before the lock, its
    reads after the lock would miss what another transaction committed while
    this one waited for it (another accept, say). PostgreSQL's READ COMMITTED
    reads the latest either way.

    Callers must have nothing to write yet: it would be committed here, before
    the lock. Pending changes raise; callers must not have flushed writes
    either, which can't be seen here.
    """
    if session.new or session.dirty or session.deleted:
        raise RuntimeError(f"{caller}: the session has changes not yet committed")
    if session.in_transaction():
        await session.commit()


async def lock_conversation(session: AsyncSession, conversation_id: int) -> None:
    """Hold a conversation's row lock until this transaction ends: starts of a
    call in one conversation take turns, so it has one live call on every
    database. (The partial unique index backs this on PostgreSQL and SQLite;
    MySQL has no partial indexes.)"""
    await _fresh_transaction(session, "lock_conversation")
    await session.exec(
        select(Conversation.id)
        .where(Conversation.id == conversation_id)
        .with_for_update()
    )


async def delete_calls(session: AsyncSession, where) -> None:
    """Delete the calls matching ``where``, with their members. Anything that
    deletes a conversation calls this first: ``call.conversation_id`` has no
    ON DELETE."""
    from sqlalchemy import delete as sa_delete

    ids = list((await session.exec(select(Call.id).where(where))).all())
    if not ids:
        return
    await session.exec(sa_delete(CallMember).where(col(CallMember.call_id).in_(ids)))
    await session.exec(sa_delete(Call).where(col(Call.id).in_(ids)))


async def live_call_for_conversation(
    session: AsyncSession, conversation_id: int
) -> Optional[Call]:
    return (
        await session.exec(
            select(Call)
            .where(
                Call.conversation_id == conversation_id,
                Call.state != CallState.ENDED.value,
            )
            .order_by(col(Call.created_at).desc())
        )
    ).first()


async def in_live_call(session: AsyncSession, user_id: int) -> Optional[str]:
    """The live call ``user_id`` has accepted and not left, if any."""
    return (
        await session.exec(
            select(Call.id)
            .join(CallMember, CallMember.call_id == Call.id)
            .where(
                CallMember.user_id == user_id,
                CallMember.state == CallMemberState.ACCEPTED.value,
                Call.state != CallState.ENDED.value,
            )
        )
    ).first()


async def live_calls_for(session: AsyncSession, user_id: int) -> List[Call]:
    """Live calls ``user_id`` is ringing in or has joined."""
    return list(
        (
            await session.exec(
                select(Call)
                .join(CallMember, CallMember.call_id == Call.id)
                .where(
                    CallMember.user_id == user_id,
                    col(CallMember.state).in_(
                        (
                            CallMemberState.RINGING.value,
                            CallMemberState.ACCEPTED.value,
                        )
                    ),
                    Call.state != CallState.ENDED.value,
                )
                .order_by(col(Call.created_at).desc())
            )
        ).all()
    )


async def recent_calls_for(
    session: AsyncSession, user_id: int, limit: int = 50
) -> List[Call]:
    """The calls ``user_id`` knew of (rung, or in), newest first."""
    return list(
        (
            await session.exec(
                select(Call)
                .join(CallMember, CallMember.call_id == Call.id)
                .where(
                    CallMember.user_id == user_id,
                    col(CallMember.state).in_(_KNOWN),
                )
                .order_by(col(Call.created_at).desc())
                .limit(limit)
            )
        ).all()
    )


async def _users(session: AsyncSession, ids: Iterable[int]) -> Dict[int, User]:
    ids = list(set(ids))
    if not ids:
        return {}
    rows = (await session.exec(select(User).where(col(User.id).in_(ids)))).all()
    return {u.id: u for u in rows}


def _brief(user: Optional[User], user_id: int) -> Dict[str, Any]:
    """A member as the events and the API name them: ``name`` is the display
    name, which may be ``None``; ``username`` is always there for an account
    that exists."""
    if user is None:
        return {"id": user_id, "name": None, "username": None, "guest": False}
    return {
        "id": user.id,
        "name": user.name,
        "username": user.username,
        "guest": bool(user.is_guest),
    }


async def call_view(
    session: AsyncSession, call: Call, members: Optional[List[CallMember]] = None
) -> Dict[str, Any]:
    """A call as the API returns it to a member."""
    members = members if members is not None else await members_of(session, call.id)
    users = await _users(session, [m.user_id for m in members])
    conv = await session.get(Conversation, call.conversation_id)
    return _view(call, members, users, bool(conv.is_group) if conv else False)


async def call_views(session: AsyncSession, calls: List[Call]) -> List[Dict[str, Any]]:
    """Several calls, as :func:`call_view`, in three queries in all."""
    if not calls:
        return []
    ids = [c.id for c in calls]
    members = (
        await session.exec(
            select(CallMember)
            .where(col(CallMember.call_id).in_(ids))
            .order_by(CallMember.id)
        )
    ).all()
    by_call: Dict[str, List[CallMember]] = {i: [] for i in ids}
    for m in members:
        by_call[m.call_id].append(m)
    users = await _users(session, [m.user_id for m in members])
    groups = {
        conv_id: is_group
        for conv_id, is_group in (
            await session.exec(
                select(Conversation.id, Conversation.is_group).where(
                    col(Conversation.id).in_({c.conversation_id for c in calls})
                )
            )
        ).all()
    }
    return [
        _view(c, by_call[c.id], users, bool(groups.get(c.conversation_id)))
        for c in calls
    ]


def _view(
    call: Call, members: List[CallMember], users: Dict[int, User], group: bool
) -> Dict[str, Any]:
    return {
        "id": call.id,
        "conversation_id": call.conversation_id,
        "group": group,
        "creator_id": call.creator_id,
        "video": bool(call.video),
        "state": call.state,
        "end_reason": call.end_reason,
        "created_at": call.created_at,
        "answered_at": call.answered_at,
        "ended_at": call.ended_at,
        "members": [
            {**_brief(users.get(m.user_id), m.user_id), "state": m.state}
            for m in members
            if m.state in _KNOWN
        ],
    }


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


async def _emit(event_type, user_ids: Iterable[int], data: Dict[str, Any]) -> None:
    from txwtf.core.events import emit_call_event

    for user_id in sorted(set(user_ids)):
        try:
            await emit_call_event(event_type, user_id, data)
        except Exception:
            logger.exception("Could not send %s to user %s", event_type, user_id)


def _present(members: Iterable[CallMember]) -> List[int]:
    """Those in the call or rung for it: accepted or ringing."""
    return [
        m.user_id
        for m in members
        if m.state in (CallMemberState.ACCEPTED.value, CallMemberState.RINGING.value)
    ]


def _blocked_present(
    user_id: int, present: Iterable[int], blocks: Set[Tuple[int, int]]
) -> bool:
    """Whether ``user_id`` has blocked someone in ``present``."""
    return any((user_id, other) in blocks for other in present if other != user_id)


async def _send_updated(session: AsyncSession, call: Call, added: bool = False) -> None:
    """``call.updated`` to each member who knows of the call. ``added``: the
    change added a member, so each recipient's ``blocked_present`` goes too."""
    from txwtf.core.events import EventType

    members = await members_of(session, call.id)
    view = await call_view(session, call, members)
    data = {"call": call.id, "state": call.state, "members": view["members"]}
    recipients = [m.user_id for m in members if m.state in _KNOWN]
    if not added:
        await _emit(EventType.CALL_UPDATED, recipients, data)
        return
    present = _present(members)
    blocks = await _blocks_among(session, [m.user_id for m in members])
    for user_id in recipients:
        await _emit(
            EventType.CALL_UPDATED,
            [user_id],
            {**data, "blocked_present": _blocked_present(user_id, present, blocks)},
        )


async def _send_ended(session: AsyncSession, call: Call) -> None:
    from txwtf.core.events import EventType

    members = await members_of(session, call.id)
    await _emit(
        EventType.CALL_ENDED,
        [m.user_id for m in members if m.state in _KNOWN],
        {"call": call.id, "reason": call.end_reason},
    )


# ---------------------------------------------------------------------------
# Who may be rung
# ---------------------------------------------------------------------------


async def conversation_members(
    session: AsyncSession, conversation_id: int
) -> Tuple[Optional[Conversation], List[int]]:
    """A conversation and its active members' ids."""
    conv = await session.get(Conversation, conversation_id)
    if conv is None:
        return None, []
    rows = (
        await session.exec(
            select(ConversationParticipant.user_id).where(
                ConversationParticipant.conversation_id == conversation_id,
                ConversationParticipant.left_at == None,  # noqa: E711
            )
        )
    ).all()
    ids = set(rows)
    if not conv.is_group:
        ids |= {i for i in (conv.participant_1_id, conv.participant_2_id) if i}
    return conv, sorted(ids)


async def _blocks_among(
    session: AsyncSession, user_ids: Iterable[int]
) -> Set[Tuple[int, int]]:
    """``(blocker, blocked)`` pairs among ``user_ids``."""
    ids = list(set(user_ids))
    if len(ids) < 2:
        return set()
    rows = (
        await session.exec(
            select(UserBlock.blocker_id, UserBlock.blocked_id).where(
                col(UserBlock.blocker_id).in_(ids), col(UserBlock.blocked_id).in_(ids)
            )
        )
    ).all()
    return {(a, b) for a, b in rows}


def caller_country(request: Optional[Any]) -> str:
    """The caller's country at this request, ``ZZ`` when unknown. Computed
    for the check and never stored with the call."""
    from txwtf.core import geo
    from txwtf.core import ratelimit as rl

    headers = getattr(request, "headers", None)
    if headers is None:
        return "ZZ"
    client = getattr(request, "client", None)
    peer = client.host if client is not None else None
    try:
        identity = rl.client_identity(peer, headers.get("x-forwarded-for"))
        return geo.country_code(identity) or "ZZ"
    except Exception:
        return "ZZ"


async def _contacts(session: AsyncSession, member_id: int, caller_id: int) -> bool:
    """``from: contacts``: a mutual follow, or someone the member has written
    to, plainly or encrypted, in a 1:1 conversation. (Every call is rung
    inside a conversation the two share, so "shares a conversation" alone
    would admit everyone.)"""
    from txwtf.core.model import DirectMessage, EncryptedMessage
    from txwtf.core.social import are_friends

    if await are_friends(session, member_id, caller_id):
        return True
    p1, p2 = sorted([member_id, caller_id])
    for model in (DirectMessage, EncryptedMessage):
        wrote = (
            await session.exec(
                select(model.id)
                .join(Conversation, Conversation.id == model.conversation_id)
                .where(
                    Conversation.is_group == False,  # noqa: E712
                    Conversation.participant_1_id == p1,
                    Conversation.participant_2_id == p2,
                    model.sender_id == member_id,
                )
                .limit(1)
            )
        ).first()
        if wrote is not None:
            return True
    return False


async def refused_by_check(
    session: AsyncSession,
    caller: User,
    member_id: int,
    blocks: Set[Tuple[int, int]],
    request: Optional[Any] = None,
    settings: Optional[Dict[str, Any]] = None,
    country: Optional[str] = None,
    check_country: bool = True,
) -> bool:
    """Whether the check refuses ringing ``member_id`` for ``caller``
    (docs/roadmap/CALLS_AND_GUESTS.md section 4), in order:

    1. calls on (checked by :func:`start_call` for the whole call);
    2. a guest caller needs ``calls.allow_anonymous`` and the member's
       ``anonymous`` set to ``allow`` (and a guest member isn't rung while
       ``calls.allow_anonymous`` is off);
    3. no block either way;
    4. the member's ``from``;
    5. the member's countries against the caller's country: under ``deny`` a
       listed country is refused, under ``allow`` anything unlisted is, ``ZZ``
       (unknown) included.
    """
    from txwtf.core.call_policy import get_call_policy

    settings = settings or await call_settings(session)
    policy = await get_call_policy(session, member_id)
    member = await session.get(User, member_id)
    if member is None:
        return True
    if (caller.is_guest or member.is_guest) and not settings["allow_anonymous"]:
        return True
    if caller.is_guest and policy is not None and policy.anonymous != "allow":
        return True
    if (caller.id, member_id) in blocks or (member_id, caller.id) in blocks:
        return True
    ring_from = policy.ring_from if policy is not None else "everyone"
    if ring_from == "accounts" and caller.is_guest:
        return True
    if ring_from == "contacts" and not await _contacts(session, member_id, caller.id):
        return True
    mode = policy.countries_mode if policy is not None else "off"
    if mode != "off" and check_country:
        listed = {c for c in (policy.countries or "").split(",") if c}
        where = country or caller_country(request)
        if mode == "deny" and where in listed:
            return True
        if mode == "allow" and where not in listed:
            return True
    return False


# ---------------------------------------------------------------------------
# Starting, answering and ending
# ---------------------------------------------------------------------------

#: A member in one of these states may join a live group call later (Joe,
#: 2026-12-09), if the check passes as if the call's creator rang them and the
#: call isn't full. Busy: they were in another call then, and may not be now.
LATE_JOIN_STATES = (
    CallMemberState.MISSED.value,
    CallMemberState.DECLINED.value,
    CallMemberState.LEFT.value,
    CallMemberState.BUSY.value,
)


def _unavailable() -> CallError:
    # The same refusal whatever the reason: the caller isn't told why, or
    # whether the other side exists.
    return CallError(ErrorCode.CallUnavailable, "This call can't be made")


def _accepted(members: List[CallMember]) -> List[CallMember]:
    return [m for m in members if m.state == CallMemberState.ACCEPTED.value]


async def _may_join_late(
    session: AsyncSession,
    call: Call,
    conv: Conversation,
    user: User,
    mine: Optional[CallMember],
    settings: Dict[str, Any],
) -> bool:
    """Whether ``user`` may join a live group call it isn't in: it was rung
    and missed, declined or left it (or was busy, or joined the group since),
    and the check passes as if the call's creator rang it now. The countries
    rule was met when it was rung, so it isn't checked again."""
    if not conv.is_group or call.state == CallState.ENDED.value:
        return False
    if mine is not None and mine.state not in LATE_JOIN_STATES:
        return False
    creator = await session.get(User, call.creator_id)
    if creator is None:
        return False
    blocks = await _blocks_among(session, [creator.id, user.id])
    return not await refused_by_check(
        session, creator, user.id, blocks, None, settings, check_country=False
    )


async def start_call(
    session: AsyncSession,
    caller: User,
    conversation_id: int,
    video: bool,
    request: Optional[Any] = None,
    session_uuid: Optional[str] = None,
) -> Tuple[Call, bool]:
    """Start a call in a conversation and ring its other members.

    Returns ``(call, created)``. A conversation's live call is returned to its
    creator and to members it rings or holds. Another member of a live group
    call may join it late (:func:`_may_join_late`): it is rung again, and
    accepts as usual. Raises ``CallUnavailable`` when calls are off, the caller
    isn't in the conversation, the check refuses a 1:1 call, a group call has
    nobody to ring, or a live call isn't the caller's to join; and
    ``CallBusy`` when the caller is in another live call.
    """
    from sqlalchemy.exc import IntegrityError

    caller_id = caller.id
    settings = await call_settings(session)
    if not settings["enabled"]:
        raise _unavailable()
    conv, member_ids = await conversation_members(session, conversation_id)
    if conv is None or caller.id not in member_ids:
        raise _unavailable()

    # Another start in this conversation waits here until this one commits,
    # then finds its call below.
    await lock_conversation(session, conversation_id)
    existing = await live_call_for_conversation(session, conversation_id)
    if existing is not None:
        return await _existing_call(session, existing, conv, caller, settings), False
    if await in_live_call(session, caller.id):
        raise CallError(ErrorCode.CallBusy, "Leave your other call first")

    others = [m for m in member_ids if m != caller.id]
    if not others:
        raise _unavailable()
    blocks = await _blocks_among(session, member_ids)
    country = _caller_country_for(request)
    states: Dict[int, str] = {}
    for other in others:
        if await refused_by_check(
            session, caller, other, blocks, request, settings, country
        ):
            states[other] = CallMemberState.REFUSED.value
        elif await in_live_call(session, other):
            states[other] = CallMemberState.BUSY.value
        else:
            states[other] = CallMemberState.RINGING.value
    rung = [m for m, s in states.items() if s == CallMemberState.RINGING.value]
    refused = [m for m, s in states.items() if s == CallMemberState.REFUSED.value]
    if not conv.is_group and refused:
        raise _unavailable()
    if conv.is_group and not [
        m for m, s in states.items() if s != CallMemberState.REFUSED.value
    ]:
        raise _unavailable()

    now = _now()
    call = Call(
        id=new_call_id(),
        conversation_id=conversation_id,
        creator_id=caller.id,
        video=bool(video),
        state=CallState.RINGING.value if rung else CallState.ENDED.value,
        end_reason=None if rung else END_NO_ANSWER,
        ended_at=None if rung else now,
        created_at=now,
    )
    session.add(call)
    try:
        await session.flush()
        session.add(
            CallMember(
                call_id=call.id,
                user_id=caller.id,
                state=CallMemberState.ACCEPTED.value,
                session_uuid=session_uuid,
                joined_at=now,
            )
        )
        for other, state in states.items():
            session.add(
                CallMember(
                    call_id=call.id,
                    user_id=other,
                    state=state,
                    rung_at=now if state == CallMemberState.RINGING.value else None,
                )
            )
        await session.commit()
    except IntegrityError:
        # Another member started one at the same moment: the partial unique
        # index allows one live call per conversation. Use theirs. (The
        # rollback expired every loaded row, so read them again.)
        await session.rollback()
        existing = await live_call_for_conversation(session, conversation_id)
        if existing is None:
            raise
        caller = await session.get(User, caller_id, populate_existing=True)
        conv = await session.get(Conversation, conversation_id, populate_existing=True)
        return await _existing_call(session, existing, conv, caller, settings), False
    await session.refresh(call)

    if rung:
        await _ring(session, call, conv, caller, rung, blocks, settings)
        _presence_changed(session, caller.id)
    else:
        # Everyone else is busy: the call ends at once, as a missed ring.
        await _send_ended(session, call)
    return call, True


async def _ring(
    session: AsyncSession,
    call: Call,
    conv: Conversation,
    caller: User,
    rung: List[int],
    blocks: Set[Tuple[int, int]],
    settings: Dict[str, Any],
) -> None:
    from txwtf.core.events import EventType

    members = await members_of(session, call.id)
    users = await _users(session, [m.user_id for m in members])
    in_call = _present(members)
    briefs = [_brief(users.get(u), u) for u in in_call]
    for user_id in rung:
        await _emit(
            EventType.CALL_RINGING,
            [user_id],
            {
                "call": call.id,
                "conversation": call.conversation_id,
                "from": _brief(caller, caller.id),
                "video": bool(call.video),
                "group": bool(conv.is_group),
                "members": briefs,
                "expires_in": settings["ring_seconds"],
                "blocked_present": _blocked_present(user_id, in_call, blocks),
            },
        )


async def _existing_call(
    session: AsyncSession,
    call: Call,
    conv: Conversation,
    caller: User,
    settings: Dict[str, Any],
) -> Call:
    """``POST /calls`` on a conversation with a live call: the call, for its
    creator and members it rings or holds; a late join for another member of
    a group; else the same refusal as any other."""
    mine = await member(session, call.id, caller.id)
    if call.creator_id == caller.id or (
        mine is not None
        and mine.state
        in (CallMemberState.RINGING.value, CallMemberState.ACCEPTED.value)
    ):
        return call
    if not await _may_join_late(session, call, conv, caller, mine, settings):
        raise _unavailable()
    if await in_live_call(session, caller.id):
        raise CallError(ErrorCode.CallBusy, "Leave your other call first")
    # Rung again: it accepts as any member does.
    locked = await lock_call(session, call.id)
    if locked is None or locked.state == CallState.ENDED.value:
        await session.rollback()
        raise _unavailable()
    mine = await member(session, call.id, caller.id)
    if mine is None:
        mine = CallMember(call_id=call.id, user_id=caller.id)
    elif mine.state not in LATE_JOIN_STATES:
        await session.rollback()
        raise _unavailable()
    mine.state = CallMemberState.RINGING.value
    mine.rung_at = _now()
    mine.left_at = None
    session.add(mine)
    await session.commit()
    await session.refresh(locked)
    await _send_updated(session, locked, added=True)
    return locked


async def _require_member(
    session: AsyncSession, call_id: str, user_id: int
) -> Tuple[Call, CallMember]:
    call = await get_call(session, call_id)
    mine = await member(session, call_id, user_id) if call is not None else None
    if call is None or mine is None or mine.state not in _KNOWN:
        raise CallError(ErrorCode.CallNotFound, "No such call")
    return call, mine


async def accept(
    session: AsyncSession,
    call_id: str,
    user: User,
    session_uuid: Optional[str],
    mint: Optional[Any] = None,
) -> Tuple[Call, Optional[Dict[str, Any]]]:
    """Accept on this device; returns the call and ``mint(call)``'s token.

    Under the call's lock: a member that is ringing accepts; one that missed,
    declined or left a live group call joins late if :func:`_may_join_late`
    allows; one already in the call on this device gets a new token, and on
    another device is refused (``CallBusy``). 409 ``CallFull`` past
    ``calls.max_members``. ``mint`` runs before the commit, so a token that
    can't be made leaves nothing accepted. The caller reads settings and
    prepares ``mint`` first: no setting may be read under the lock.
    """
    from txwtf.core.events import EventType

    settings = await call_settings(session)
    call, mine = await _require_member_or_late(session, call_id, user)
    conv = await session.get(Conversation, call.conversation_id)
    late_ok = (mine is None or mine.state in LATE_JOIN_STATES) and await _may_join_late(
        session, call, conv, user, mine, settings
    )
    other_call = await in_live_call(session, user.id)

    try:
        call = await lock_call(session, call_id)
        mine = await member(session, call_id, user.id)
        if call is None or call.state == CallState.ENDED.value:
            raise CallError(ErrorCode.CallEnded, "This call has ended")
        if mine is not None and mine.state == CallMemberState.ACCEPTED.value:
            if mine.session_uuid != session_uuid:
                raise CallError(
                    ErrorCode.CallBusy, "You're in this call on another device"
                )
            token = mint(call) if mint is not None else None
            await session.commit()
            return call, token
        # a member not rung for it joins late: the update says who it blocked
        joined_late = mine is None or mine.state != CallMemberState.RINGING.value
        if not joined_late:
            pass
        elif not late_ok:
            raise CallError(ErrorCode.CallEnded, "This call is no longer ringing you")
        if other_call is not None and other_call != call_id:
            raise CallError(ErrorCode.CallBusy, "Leave your other call first")
        if (
            len(_accepted(await members_of(session, call_id)))
            >= settings["max_members"]
        ):
            raise CallError(ErrorCode.CallFull, "This call is full")

        now = _now()
        if mine is None:
            mine = CallMember(call_id=call_id, user_id=user.id)
        mine.state = CallMemberState.ACCEPTED.value
        mine.session_uuid = session_uuid
        mine.joined_at = now
        mine.left_at = None
        session.add(mine)
        if call.state == CallState.RINGING.value:
            call.state = CallState.ACTIVE.value
            call.answered_at = now
            session.add(call)
        token = mint(call) if mint is not None else None
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    await session.refresh(call)

    await _emit(
        EventType.CALL_ANSWERED_ELSEWHERE,
        [user.id],
        {
            "call": call.id,
            "state": CallMemberState.ACCEPTED.value,
            "session": session_uuid,
        },
    )
    await _send_updated(session, call, added=joined_late)
    _presence_changed(session, user.id)
    return call, token


async def _require_member_or_late(
    session: AsyncSession, call_id: str, user: User
) -> Tuple[Call, Optional[CallMember]]:
    """The call and the user's row in it; for a late joiner with no row (it
    joined the group after the call started), the row is None."""
    call = await get_call(session, call_id)
    if call is None:
        raise CallError(ErrorCode.CallNotFound, "No such call")
    mine = await member(session, call_id, user.id)
    if mine is not None and mine.state in _KNOWN:
        return call, mine
    if mine is not None and mine.state == CallMemberState.REFUSED.value:
        raise CallError(ErrorCode.CallNotFound, "No such call")
    _, member_ids = await conversation_members(session, call.conversation_id)
    if user.id not in member_ids:
        raise CallError(ErrorCode.CallNotFound, "No such call")
    return call, mine


async def decline(
    session: AsyncSession, call_id: str, user: User, session_uuid: Optional[str]
) -> Call:
    """Decline on every device."""
    from txwtf.core.events import EventType

    await _require_member(session, call_id, user.id)
    try:
        call = await lock_call(session, call_id)
        mine = await member(session, call_id, user.id)
        if (
            call is None
            or mine is None
            or mine.state != CallMemberState.RINGING.value
            or call.state == CallState.ENDED.value
        ):
            await session.commit()
            return call
        mine.state = CallMemberState.DECLINED.value
        mine.left_at = _now()
        session.add(mine)
        outcome = await _settle(session, call)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    await _emit(
        EventType.CALL_ANSWERED_ELSEWHERE,
        [user.id],
        {
            "call": call.id,
            "state": CallMemberState.DECLINED.value,
            "session": session_uuid,
        },
    )
    await _announce(session, call, outcome)
    return call


async def leave(session: AsyncSession, call_id: str, user: User) -> Call:
    """Leave (or, for a caller still ringing, hang up). The call ends when
    fewer than two members are left in it and nobody else is ringing."""
    await _require_member(session, call_id, user.id)
    try:
        call = await lock_call(session, call_id)
        mine = await member(session, call_id, user.id)
        if call is None or call.state == CallState.ENDED.value or mine is None:
            await session.commit()
            return call
        if mine.state == CallMemberState.RINGING.value:
            await session.rollback()
            return await decline(session, call_id, user, None)
        if mine.state != CallMemberState.ACCEPTED.value:
            await session.commit()
            return call
        mine.state = CallMemberState.LEFT.value
        mine.left_at = _now()
        session.add(mine)
        outcome = await _settle(session, call, leaver=user.id)
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    await _announce(session, call, outcome)
    _presence_changed(session, user.id)
    return call


async def _settle(
    session: AsyncSession, call: Call, leaver: Optional[int] = None
) -> Tuple[str, List[int]]:
    """Under the call's lock, after a member's change: end the call if it
    should. Returns ``("ended", [members still in it])`` or ``("updated",
    [])``; the caller commits, then :func:`_announce` tells everyone."""
    await session.flush()
    members = await members_of(session, call.id)
    accepted = _accepted(members)
    ringing = [m for m in members if m.state == CallMemberState.RINGING.value]
    others = [m for m in members if m.user_id != call.creator_id]
    reason = None
    if call.state == CallState.ACTIVE.value:
        # A lone member waits while others still ring.
        if not accepted or (len(accepted) < 2 and not ringing):
            reason = END_HANGUP
    else:  # still ringing
        if leaver == call.creator_id or not accepted:
            reason = END_HANGUP
        elif not ringing:
            rung = [
                m
                for m in others
                if m.state
                in (CallMemberState.DECLINED.value, CallMemberState.MISSED.value)
            ]
            declined_all = rung and all(
                m.state == CallMemberState.DECLINED.value for m in rung
            )
            reason = END_DECLINED if declined_all else END_NO_ANSWER
    if reason is None:
        return "updated", []
    now = _now()
    call.state = CallState.ENDED.value
    call.end_reason = reason
    call.ended_at = now
    session.add(call)
    still_in = []
    for m in members:
        if m.state == CallMemberState.RINGING.value:
            m.state = CallMemberState.MISSED.value
            session.add(m)
        elif m.state == CallMemberState.ACCEPTED.value:
            m.state = CallMemberState.LEFT.value
            m.left_at = now
            session.add(m)
            still_in.append(m.user_id)
    return "ended", still_in


async def _announce(
    session: AsyncSession, call: Call, outcome: Tuple[str, List[int]]
) -> None:
    """After the commit: the events :func:`_settle` decided on."""
    kind, still_in = outcome
    if kind == "ended":
        await _send_ended(session, call)
        for user_id in still_in:
            _presence_changed(session, user_id)
    else:
        await _send_updated(session, call)


async def sweep(
    session: AsyncSession, now: Optional[datetime] = None
) -> Dict[str, int]:
    """Every 5 s, on any worker: members not answering within
    ``calls.ring_seconds`` are missed, and calls nobody accepted end
    ``no_answer``. Each call is handled under its lock, in its own
    transaction, so a racing accept either lands first or sees the end."""
    now = now or _now()
    settings = await call_settings(session)
    cutoff = now - timedelta(seconds=settings["ring_seconds"])
    call_ids = sorted(
        set(
            (
                await session.exec(
                    select(CallMember.call_id)
                    .join(Call, Call.id == CallMember.call_id)
                    .where(
                        CallMember.state == CallMemberState.RINGING.value,
                        Call.state != CallState.ENDED.value,
                        CallMember.rung_at < cutoff,
                    )
                )
            ).all()
        )
    )
    await session.commit()
    missed = ended = 0
    for call_id in call_ids:
        try:
            call = await lock_call(session, call_id)
            if call is None or call.state == CallState.ENDED.value:
                await session.commit()
                continue
            stale = [
                m
                for m in await members_of(session, call_id)
                if m.state == CallMemberState.RINGING.value
                and m.rung_at is not None
                and _aware(m.rung_at) < cutoff
            ]
            for m in stale:
                m.state = CallMemberState.MISSED.value
                session.add(m)
            outcome = await _settle(session, call)
            await session.commit()
        except Exception:
            await session.rollback()
            logger.exception("Call sweep failed for call %s", call_id)
            continue
        missed += len(stale)
        ended += outcome[0] == "ended"
        await _announce(session, call, outcome)
    return {"missed": missed, "ended": ended}


def _caller_country_for(request: Optional[Any]) -> Optional[str]:
    """The caller's country for the check, computed once per call."""
    return caller_country(request)


def _presence_changed(session: AsyncSession, user_id: int) -> None:
    """A member joined or left a call: tell whoever may see "in a call", off
    the request path (:mod:`txwtf.core.call_presence`)."""
    from txwtf.core.call_presence import schedule_in_call_changed

    schedule_in_call_changed(session, user_id)
