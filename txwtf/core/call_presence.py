"""Who sees that someone is "in a call" (CALLS_AND_GUESTS.md section 3, C1c).

The user's ``in_call`` setting (their ``CallPolicy``) decides:

- ``mutuals`` (the default): their mutual follows see it, as a
  ``user.in_call`` event on each mutual's ``events.user.<id>`` and as
  ``in_call`` in ``GET /user/{username}/status`` when a mutual asks. It is
  never on the open ``events.user.*.status`` channel, which any account reads.
- ``busy``: nobody sees "in a call". While the call lasts their status reads
  ``busy`` wherever it is shown, unless they set ``invisible`` or ``dnd``
  themselves.

Either way, a caller who rings them during a call finds them busy
(:func:`txwtf.core.calls.start_call`).
"""

import asyncio
import logging
from typing import List, Optional

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.model import Follow, User, UserStatus

logger = logging.getLogger(__name__)

IN_CALL_MUTUALS = "mutuals"
IN_CALL_BUSY = "busy"


async def in_call_mode(session: AsyncSession, user_id: int) -> str:
    from txwtf.core.call_policy import get_call_policy

    policy = await get_call_policy(session, user_id)
    return policy.in_call if policy is not None else IN_CALL_MUTUALS


async def mutual_follows(session: AsyncSession, user_id: int) -> List[int]:
    """Ids of users who follow ``user_id`` and whom it follows back."""
    following = set(
        (
            await session.exec(
                select(Follow.following_id).where(Follow.follower_id == user_id)
            )
        ).all()
    )
    if not following:
        return []
    followers = set(
        (
            await session.exec(
                select(Follow.follower_id).where(Follow.following_id == user_id)
            )
        ).all()
    )
    return sorted((following & followers) - {user_id})


async def shows_busy(session: AsyncSession, user: User) -> bool:
    """Whether ``user``'s status should read busy for being in a call."""
    from txwtf.core.calls import in_live_call

    if user.manual_status in (UserStatus.INVISIBLE.value, UserStatus.DND.value):
        return False
    if await in_live_call(session, user.id) is None:
        return False
    return await in_call_mode(session, user.id) == IN_CALL_BUSY


async def in_call_for_viewer(
    session: AsyncSession, user: User, viewer_id: Optional[int]
) -> Optional[bool]:
    """What ``viewer_id`` may know of ``user`` being in a call: True or False
    for a mutual follow under ``mutuals``, None (not shown) otherwise."""
    from txwtf.core.calls import in_live_call
    from txwtf.core.social import are_friends

    if viewer_id is None or viewer_id == user.id:
        if viewer_id == user.id:
            return await in_live_call(session, user.id) is not None
        return None
    if await in_call_mode(session, user.id) != IN_CALL_MUTUALS:
        return None
    if not await are_friends(session, user.id, viewer_id):
        return None
    return await in_live_call(session, user.id) is not None


async def in_call_changed(session: AsyncSession, user_id: int) -> None:
    """``user_id`` joined or left a call, or changed its ``in_call`` rule: tell
    its mutuals, or recompute its status, as the rule says. While the user is
    invisible, mutuals are only ever told it isn't in a call."""
    from txwtf.core import update_user_status
    from txwtf.core.calls import in_live_call
    from txwtf.core.events import EventCategory, EventType, emit_call_event

    user = await session.get(User, user_id)
    if user is None:
        return
    mode = await in_call_mode(session, user_id)
    # Busy, or back from it: the status (shown wherever it is now) follows.
    await update_user_status(session, user)
    if mode == IN_CALL_BUSY:
        in_call = False
    else:
        in_call = await in_live_call(session, user_id) is not None
    if user.manual_status == UserStatus.INVISIBLE.value:
        in_call = False
    for mutual in await mutual_follows(session, user_id):
        try:
            await emit_call_event(
                EventType.USER_IN_CALL,
                mutual,
                {"user_id": user.id, "username": user.username, "in_call": in_call},
                category=EventCategory.USER,
            )
        except Exception:
            logger.exception("Could not send user.in_call to %s", mutual)


# Fan-outs in flight, so they aren't collected mid-run and tests can wait.
_pending: "set[asyncio.Task]" = set()


def schedule_in_call_changed(session: AsyncSession, user_id: int) -> None:
    """Run :func:`in_call_changed` off the request path, in its own session."""
    engine = session.bind

    async def run():
        from txwtf.core.db import SYSTEM_USER_ID, get_session

        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as own:
                await in_call_changed(own, user_id)
        except Exception:
            logger.exception("Call presence fan-out failed for user %s", user_id)

    try:
        task = asyncio.get_running_loop().create_task(run())
    except RuntimeError:
        return
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def drain() -> None:
    """Wait for the fan-outs in flight (tests).

    Waits only for the unfinished ones of this loop. A finished fan-out leaves
    ``_pending`` in a done callback, which runs only once this yields, and
    gathering finished tasks never yields: looping on ``_pending`` itself spun
    forever whenever one finished just before this looked. A fan-out of another
    test's closed loop never finishes.
    """
    loop = asyncio.get_running_loop()
    while True:
        running = [t for t in _pending if t.get_loop() is loop and not t.done()]
        if not running:
            return
        await asyncio.gather(*running, return_exceptions=True)
