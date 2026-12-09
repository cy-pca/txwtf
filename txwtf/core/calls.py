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
- ``call.updated`` to the members who know of the call, on any change;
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
    }


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


async def get_call(session: AsyncSession, call_id: str) -> Optional[Call]:
    return await session.get(Call, call_id)


async def members_of(session: AsyncSession, call_id: str) -> List[CallMember]:
    return list(
        (
            await session.exec(
                select(CallMember)
                .where(CallMember.call_id == call_id)
                .order_by(CallMember.id)
            )
        ).all()
    )


async def member(
    session: AsyncSession, call_id: str, user_id: int
) -> Optional[CallMember]:
    return (
        await session.exec(
            select(CallMember).where(
                CallMember.call_id == call_id, CallMember.user_id == user_id
            )
        )
    ).first()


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
    if user is None:
        return {"id": user_id, "name": None, "guest": False}
    return {"id": user.id, "name": user.name, "guest": bool(user.is_guest)}


async def call_view(
    session: AsyncSession, call: Call, members: Optional[List[CallMember]] = None
) -> Dict[str, Any]:
    """A call as the API returns it to a member."""
    members = members if members is not None else await members_of(session, call.id)
    users = await _users(session, [m.user_id for m in members])
    conv = await session.get(Conversation, call.conversation_id)
    return {
        "id": call.id,
        "conversation_id": call.conversation_id,
        "group": bool(conv.is_group) if conv is not None else False,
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


async def _send_updated(session: AsyncSession, call: Call) -> None:
    from txwtf.core.events import EventType

    members = await members_of(session, call.id)
    view = await call_view(session, call, members)
    await _emit(
        EventType.CALL_UPDATED,
        [m.user_id for m in members if m.state in _KNOWN],
        {"call": call.id, "state": call.state, "members": view["members"]},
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


async def refused_by_check(
    session: AsyncSession,
    caller: User,
    member_id: int,
    blocks: Set[Tuple[int, int]],
    request: Optional[Any] = None,
) -> bool:
    """Whether the check refuses ringing ``member_id`` for ``caller``.

    C1c checks blocks either way; C1d adds the guest rules, the member's
    ``from`` and countries (docs/roadmap/CALLS_AND_GUESTS.md section 4).
    """
    return (caller.id, member_id) in blocks or (member_id, caller.id) in blocks


# ---------------------------------------------------------------------------
# Starting, answering and ending
# ---------------------------------------------------------------------------


def _unavailable() -> CallError:
    # The same refusal whatever the reason: the caller isn't told why, or
    # whether the other side exists.
    return CallError(ErrorCode.CallUnavailable, "This call can't be made")


async def start_call(
    session: AsyncSession,
    caller: User,
    conversation_id: int,
    video: bool,
    request: Optional[Any] = None,
) -> Tuple[Call, bool]:
    """Start a call in a conversation and ring its other members.

    Returns ``(call, created)``: a conversation's live call is returned as it
    is. Raises ``CallUnavailable`` when calls are off, the caller isn't in the
    conversation, a 1:1 call is refused, or a group call has nobody to ring,
    and ``CallBusy`` when the caller is in another live call.
    """
    from txwtf.core.events import EventType

    settings = await call_settings(session)
    if not settings["enabled"]:
        raise _unavailable()
    conv, member_ids = await conversation_members(session, conversation_id)
    if conv is None or caller.id not in member_ids:
        raise _unavailable()

    existing = await live_call_for_conversation(session, conversation_id)
    if existing is not None:
        return existing, False
    if await in_live_call(session, caller.id):
        raise CallError(ErrorCode.CallBusy, "Leave your other call first")

    others = [m for m in member_ids if m != caller.id]
    if not others:
        raise _unavailable()
    blocks = await _blocks_among(session, member_ids)
    states: Dict[int, str] = {}
    for other in others:
        if await refused_by_check(session, caller, other, blocks, request):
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
        state=CallState.RINGING.value,
        created_at=now,
    )
    session.add(call)
    await session.flush()
    session.add(
        CallMember(
            call_id=call.id,
            user_id=caller.id,
            state=CallMemberState.ACCEPTED.value,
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
    if not rung:
        # Everyone else is busy: a 1:1 call ends at once, as a missed ring.
        call.state = CallState.ENDED.value
        call.end_reason = END_NO_ANSWER
        call.ended_at = now
        session.add(call)
    await session.commit()
    await session.refresh(call)

    if rung:
        members = await members_of(session, call.id)
        users = await _users(session, [m.user_id for m in members])
        in_call = [
            m.user_id
            for m in members
            if m.state
            in (CallMemberState.ACCEPTED.value, CallMemberState.RINGING.value)
        ]
        briefs = [_brief(users.get(u), u) for u in in_call]
        for user_id in rung:
            await _emit(
                EventType.CALL_RINGING,
                [user_id],
                {
                    "call": call.id,
                    "conversation": conversation_id,
                    "from": _brief(caller, caller.id),
                    "video": bool(video),
                    "group": bool(conv.is_group),
                    "members": briefs,
                    "expires_in": settings["ring_seconds"],
                    "blocked_present": any(
                        (user_id, other) in blocks for other in in_call
                    ),
                },
            )
        await _presence_changed(session, caller.id)
    else:
        await _send_ended(session, call)
    return call, True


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
) -> Call:
    """Accept on this device. 409 ``CallFull`` past ``calls.max_members``."""
    from txwtf.core.events import EventType

    call, mine = await _require_member(session, call_id, user.id)
    if call.state == CallState.ENDED.value:
        raise CallError(ErrorCode.CallEnded, "This call has ended")
    if mine.state == CallMemberState.ACCEPTED.value:
        return call
    if mine.state != CallMemberState.RINGING.value:
        raise CallError(ErrorCode.CallEnded, "This call is no longer ringing you")
    if await in_live_call(session, user.id):
        raise CallError(ErrorCode.CallBusy, "Leave your other call first")
    settings = await call_settings(session)
    accepted = [
        m
        for m in await members_of(session, call_id)
        if m.state == CallMemberState.ACCEPTED.value
    ]
    if len(accepted) >= settings["max_members"]:
        raise CallError(ErrorCode.CallFull, "This call is full")

    now = _now()
    mine.state = CallMemberState.ACCEPTED.value
    mine.session_uuid = session_uuid
    mine.joined_at = now
    session.add(mine)
    if call.state == CallState.RINGING.value:
        call.state = CallState.ACTIVE.value
        call.answered_at = now
        session.add(call)
    await session.commit()
    await session.refresh(call)

    await _emit(
        EventType.CALL_ANSWERED_ELSEWHERE,
        [user.id],
        {"call": call.id, "state": mine.state, "session": session_uuid},
    )
    await _send_updated(session, call)
    await _presence_changed(session, user.id)
    return call


async def decline(
    session: AsyncSession, call_id: str, user: User, session_uuid: Optional[str]
) -> Call:
    """Decline on every device."""
    from txwtf.core.events import EventType

    call, mine = await _require_member(session, call_id, user.id)
    if mine.state != CallMemberState.RINGING.value or call.state == (
        CallState.ENDED.value
    ):
        return call
    mine.state = CallMemberState.DECLINED.value
    mine.left_at = _now()
    session.add(mine)
    await session.commit()
    await _emit(
        EventType.CALL_ANSWERED_ELSEWHERE,
        [user.id],
        {"call": call.id, "state": mine.state, "session": session_uuid},
    )
    await _settle(session, call)
    return call


async def leave(session: AsyncSession, call_id: str, user: User) -> Call:
    """Leave (or, for a caller still ringing, hang up). The call ends when
    fewer than two members are left in it."""
    call, mine = await _require_member(session, call_id, user.id)
    if call.state == CallState.ENDED.value:
        return call
    if mine.state == CallMemberState.RINGING.value:
        return await decline(session, call_id, user, None)
    if mine.state != CallMemberState.ACCEPTED.value:
        return call
    mine.state = CallMemberState.LEFT.value
    mine.left_at = _now()
    session.add(mine)
    await session.commit()
    await _settle(session, call, leaver=user.id)
    await _presence_changed(session, user.id)
    return call


async def _end(session: AsyncSession, call: Call, reason: str) -> None:
    now = _now()
    call.state = CallState.ENDED.value
    call.end_reason = reason
    call.ended_at = now
    session.add(call)
    still_in = []
    for m in await members_of(session, call.id):
        if m.state == CallMemberState.RINGING.value:
            m.state = CallMemberState.MISSED.value
            session.add(m)
        elif m.state == CallMemberState.ACCEPTED.value:
            m.state = CallMemberState.LEFT.value
            m.left_at = now
            session.add(m)
            still_in.append(m.user_id)
    await session.commit()
    await _send_ended(session, call)
    for user_id in still_in:
        await _presence_changed(session, user_id)


async def _settle(
    session: AsyncSession, call: Call, leaver: Optional[int] = None
) -> None:
    """After a member's change: end the call if it should, else tell everyone."""
    await session.refresh(call)
    if call.state == CallState.ENDED.value:
        return
    members = await members_of(session, call.id)
    accepted = [m for m in members if m.state == CallMemberState.ACCEPTED.value]
    ringing = [m for m in members if m.state == CallMemberState.RINGING.value]
    others = [m for m in members if m.user_id != call.creator_id]
    if call.state == CallState.ACTIVE.value:
        if len(accepted) < 2 and not ringing:
            await _end(session, call, END_HANGUP)
            return
        if not accepted:
            await _end(session, call, END_HANGUP)
            return
    else:  # still ringing
        if leaver == call.creator_id or not accepted:
            await _end(session, call, END_HANGUP)
            return
        if not ringing:
            rung = [
                m
                for m in others
                if m.state
                in (CallMemberState.DECLINED.value, CallMemberState.MISSED.value)
            ]
            declined_all = rung and all(
                m.state == CallMemberState.DECLINED.value for m in rung
            )
            await _end(session, call, END_DECLINED if declined_all else END_NO_ANSWER)
            return
    await _send_updated(session, call)


async def sweep(
    session: AsyncSession, now: Optional[datetime] = None
) -> Dict[str, int]:
    """Every 5 s, on any worker: members not answering within
    ``calls.ring_seconds`` are missed, and calls nobody accepted end
    ``no_answer``. Safe to run concurrently: each change re-reads its row."""
    now = now or _now()
    settings = await call_settings(session)
    cutoff = now - timedelta(seconds=settings["ring_seconds"])
    stale = (
        await session.exec(
            select(CallMember)
            .join(Call, Call.id == CallMember.call_id)
            .where(
                CallMember.state == CallMemberState.RINGING.value,
                Call.state != CallState.ENDED.value,
                CallMember.rung_at < cutoff,
            )
        )
    ).all()
    touched: Dict[str, Call] = {}
    for m in stale:
        m.state = CallMemberState.MISSED.value
        session.add(m)
        call = await session.get(Call, m.call_id)
        if call is not None:
            touched[call.id] = call
    if stale:
        await session.commit()
    ended = 0
    for call in touched.values():
        await _settle(session, call)
        if call.state == CallState.ENDED.value:
            ended += 1
    return {"missed": len(stale), "ended": ended}


async def _presence_changed(session: AsyncSession, user_id: int) -> None:
    """A member joined or left a call: tell whoever may see "in a call"."""
    try:
        from txwtf.core.call_presence import in_call_changed

        await in_call_changed(session, user_id)
    except Exception:
        logger.exception("Could not update call presence for user %s", user_id)
