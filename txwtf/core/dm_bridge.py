"""
Bridged conversations: direct messages that reach a Direct Connect hub.

A sublevels hub carries TX.WTF conversations to its NMDC users, who read them
in plaintext: it posts and reads with an NMDC user's own TX.WTF session, and
signs in its NMDC guests as hub guests (``POST /guest/login/hub``). Such a
conversation can't be end-to-end encrypted: its NMDC side couldn't read it.
See docs/ENCRYPTED_MESSAGING.md, "Bridged conversations".

A conversation is bridged when either:

- a participant marked it (``Conversation.bridged_at``, ``POST
  /social/dm/conversations/{id}/bridged``). The mark needs participation
  only: a participant already holds the plaintext and may decline encryption,
  so marking their own conversation reveals nothing and takes away nothing
  they couldn't. It's set once and never cleared, so it can only keep a
  conversation unencrypted. Or
- an active participant (``left_at`` null) is a hub guest (``guest_key``
  starting ``hub:``), which needs no mark.

``mark_conversation_encrypted`` refuses a bridged conversation
(``E2EEConversationBridged``). A conversation encrypted before it was bridged
stays encrypted.

It refuses one with any other active guest too (``E2EEConversationHasGuest``):
guests have no /e2ee routes. A hub guest's conversation answers as bridged,
the more specific reason. ``encryption_flags`` gives clients both answers,
``bridged`` and ``can_encrypt``, so they needn't work out the reasons.
"""

from datetime import datetime, timezone
from typing import Dict, Iterable, Set

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.codes import ErrorCode
from txwtf.core.errors import SocialError
from txwtf.core.guests import HUB_KEY_PREFIX
from txwtf.core.model import Conversation, ConversationParticipant, User


async def bridged_conversation_ids(
    session: AsyncSession, conversation_ids: Iterable[int]
) -> Set[int]:
    """Which of ``conversation_ids`` are bridged: marked, or with an active
    hub guest."""
    ids = list(conversation_ids)
    if not ids:
        return set()
    marked = await session.exec(
        select(Conversation.id).where(
            col(Conversation.id).in_(ids),
            Conversation.bridged_at != None,  # noqa: E711
        )
    )
    with_hub_guest = await session.exec(
        select(ConversationParticipant.conversation_id)
        .join(User, User.id == ConversationParticipant.user_id)
        .where(
            col(ConversationParticipant.conversation_id).in_(ids),
            ConversationParticipant.left_at == None,  # noqa: E711
            User.is_guest == True,  # noqa: E712
            col(User.guest_key).startswith(HUB_KEY_PREFIX),
        )
    )
    return set(marked.all()) | set(with_hub_guest.all())


async def is_bridged(session: AsyncSession, conversation_id: int) -> bool:
    return conversation_id in await bridged_conversation_ids(session, [conversation_id])


async def guest_conversation_ids(
    session: AsyncSession, conversation_ids: Iterable[int]
) -> Set[int]:
    """Which of ``conversation_ids`` have an active guest participant, hub
    guest or not."""
    ids = list(conversation_ids)
    if not ids:
        return set()
    rows = await session.exec(
        select(ConversationParticipant.conversation_id)
        .join(User, User.id == ConversationParticipant.user_id)
        .where(
            col(ConversationParticipant.conversation_id).in_(ids),
            ConversationParticipant.left_at == None,  # noqa: E711
            User.is_guest == True,  # noqa: E712
        )
    )
    return set(rows.all())


async def encryption_flags(
    session: AsyncSession, conversations: Iterable[Conversation]
) -> Dict[int, Dict[str, bool]]:
    """For each conversation, ``{"bridged": ..., "can_encrypt": ...}``, as
    ConversationResponse carries them. ``can_encrypt`` is false once it's
    encrypted, when it's bridged, or with an active guest."""
    convs = list(conversations)
    ids = [c.id for c in convs]
    bridged = await bridged_conversation_ids(session, ids)
    with_guest = await guest_conversation_ids(session, ids)
    return {
        c.id: {
            "bridged": c.id in bridged,
            "can_encrypt": not c.is_encrypted
            and c.id not in bridged
            and c.id not in with_guest,
        }
        for c in convs
    }


async def mark_conversation_bridged(
    session: AsyncSession, conversation_id: int, user_id: int
) -> Conversation:
    """Mark ``conversation_id`` bridged, for its participant ``user_id``.
    Idempotent: the first mark's time is kept. Raises
    ``ConversationAccessDenied`` for anyone who isn't an active participant,
    as the other conversation routes do."""
    part = (
        await session.exec(
            select(ConversationParticipant).where(
                ConversationParticipant.conversation_id == conversation_id,
                ConversationParticipant.user_id == user_id,
                ConversationParticipant.left_at == None,  # noqa: E711
            )
        )
    ).first()
    if part is None:
        raise SocialError(
            ErrorCode.ConversationAccessDenied,
            "Not a participant in this conversation",
        )
    conv = await session.get(Conversation, conversation_id)
    if conv.bridged_at is None:
        conv.bridged_at = datetime.now(timezone.utc)
        session.add(conv)
        await session.commit()
        await session.refresh(conv)
    return conv
