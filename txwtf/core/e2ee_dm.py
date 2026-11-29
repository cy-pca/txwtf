"""End-to-end-encrypted direct messages (Phase E2 — server side).

See docs/roadmap/E2EE.md. The server is a zero-knowledge store-and-forward for
encrypted DMs: it holds only opaque ciphertext (the message body encrypted
client-side under a random content key) plus, per recipient, that content key
wrapped to the recipient's Double Ratchet session and an opaque ratchet header.
It never sees a plaintext body or a key that decrypts one.

Responsibilities here:

- **Cutover** a conversation to encrypted mode, hiding legacy plaintext history.
- **Send** an encrypted message: store the ciphertext plus one wrapped-key row
  per recipient, bump unread counters, and notify recipients.
- **List** a user's encrypted messages, returning their own wrapped-key row only
  when it has been *released* (paid content stays locked until purchase).
- **Unlock** a paid encrypted message: charge scrip (mirroring plaintext
  ``unlock_dm``) and release that buyer's wrapped key.

Message ordering, membership, and disappearing-message parity mirror the
plaintext DM path; only the payload is opaque.
"""

import logging
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional, Union

from sqlmodel import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core.codes import ErrorCode
from txwtf.core.errors import E2EEError, SocialError
from txwtf.core.model import (
    Conversation,
    ConversationParticipant,
    DirectMessage,
    EncryptedMessage,
    EncryptedMessageKey,
    User,
)

logger = logging.getLogger(__name__)

# Bound the ciphertext a client may store to keep a single opaque blob sane.
MAX_CIPHERTEXT_LEN = 262144  # 256 KiB of base64/framing


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _resolve_user_id(session: AsyncSession, user: Union[int, str]) -> int:
    """Resolve a recipient reference (id or local username) to a user id."""
    if isinstance(user, int):
        row = await session.get(User, user)
    else:
        row = (await session.exec(select(User).where(User.username == user))).first()
    if row is None:
        raise E2EEError(ErrorCode.E2EERecipientKeyMissing, f"Unknown recipient: {user}")
    return row.id


async def _load_conversation(
    session: AsyncSession, conversation_id: int
) -> Conversation:
    conv = (
        await session.exec(
            select(Conversation).where(Conversation.id == conversation_id)
        )
    ).first()
    if conv is None:
        raise SocialError(ErrorCode.ConversationAccessDenied, "Conversation not found")
    return conv


async def _active_participant_ids(
    session: AsyncSession, conversation_id: int
) -> List[int]:
    rows = await session.exec(
        select(ConversationParticipant.user_id).where(
            ConversationParticipant.conversation_id == conversation_id,
            ConversationParticipant.left_at == None,  # noqa: E711
        )
    )
    return list(rows)


async def _verify_participant(
    session: AsyncSession, conversation_id: int, user_id: int
) -> None:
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


async def mark_conversation_encrypted(
    session: AsyncSession,
    conversation_id: int,
    user_id: int,
    do_commit: bool = True,
) -> Conversation:
    """Cut a conversation over to end-to-end-encrypted mode.

    Sets ``is_encrypted`` and soft-deletes any legacy plaintext
    :class:`DirectMessage` history so the server no longer serves readable
    content for the conversation. Idempotent.
    """
    await _verify_participant(session, conversation_id, user_id)
    conv = await _load_conversation(session, conversation_id)

    if not conv.is_encrypted:
        conv.is_encrypted = True
        # Hide legacy plaintext history at cutover.
        await session.exec(
            update(DirectMessage)
            .where(
                DirectMessage.conversation_id == conversation_id,
                DirectMessage.deleted == False,  # noqa: E712
            )
            .values(deleted=True, deleted_at=_now())
        )
    if do_commit:
        await session.commit()
        await session.refresh(conv)
    return conv


async def send_encrypted_message(
    session: AsyncSession,
    conversation_id: int,
    sender_id: int,
    *,
    ciphertext: str,
    recipient_keys: List[Dict[str, Any]],
    algorithm: str = "dr-v1",
    envelope: Optional[str] = None,
    price_scrip: Optional[Decimal] = None,
    expires_in: Optional[int] = None,
    auto_encrypt: bool = True,
    do_commit: bool = True,
) -> EncryptedMessage:
    """Send an end-to-end-encrypted direct message.

    ``ciphertext`` is the opaque, client-encrypted body. ``recipient_keys`` is a
    list of ``{"recipient": <id|username>, "wrapped_key": str, "header": str}``
    entries — one per *other* active participant — carrying the content key
    wrapped to that recipient's ratchet session. The set of recipients must
    exactly cover the other active participants.

    If the conversation is not yet encrypted and ``auto_encrypt`` is true it is
    cut over first (hiding legacy plaintext); otherwise
    ``E2EEConversationNotEncrypted`` is raised.

    Paid messages (``price_scrip`` > 0) store each recipient's wrapped key with
    ``released=False`` so the body stays locked until the recipient pays via
    :func:`unlock_encrypted_message`.
    """
    await _verify_participant(session, conversation_id, sender_id)
    conv = await _load_conversation(session, conversation_id)

    if not conv.is_encrypted:
        if not auto_encrypt:
            raise E2EEError(
                ErrorCode.E2EEConversationNotEncrypted,
                "Conversation is not encrypted",
            )
        await mark_conversation_encrypted(
            session, conversation_id, sender_id, do_commit=False
        )

    if not ciphertext or not isinstance(ciphertext, str) or not ciphertext.strip():
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial, "Ciphertext must be non-empty"
        )
    if len(ciphertext) > MAX_CIPHERTEXT_LEN:
        raise E2EEError(ErrorCode.E2EEInvalidKeyMaterial, "Ciphertext too large")

    # Resolve and validate recipient key set against active participants.
    expected = set(await _active_participant_ids(session, conversation_id))
    expected.discard(sender_id)

    resolved: Dict[int, Dict[str, Any]] = {}
    for entry in recipient_keys or []:
        if "recipient" not in entry or "wrapped_key" not in entry:
            raise E2EEError(
                ErrorCode.E2EEInvalidKeyMaterial,
                "Each recipient key needs 'recipient' and 'wrapped_key'",
            )
        rid = await _resolve_user_id(session, entry["recipient"])
        wrapped = entry["wrapped_key"]
        if not wrapped or not isinstance(wrapped, str):
            raise E2EEError(
                ErrorCode.E2EEInvalidKeyMaterial, "wrapped_key must be a string"
            )
        resolved[rid] = {"wrapped_key": wrapped, "header": entry.get("header")}

    if set(resolved.keys()) != expected:
        raise E2EEError(
            ErrorCode.E2EERecipientKeyMissing,
            "recipient_keys must cover exactly the other active participants",
        )

    # Paid-content parity with plaintext DMs.
    is_paid_content = False
    price_value: Optional[Decimal] = None
    if price_scrip is not None:
        price_value = Decimal(str(price_scrip))
        if price_value <= 0:
            raise SocialError(ErrorCode.InvalidInput, "price_scrip must be positive")
        is_paid_content = True

    # Disappearing-message expiry (explicit overrides conversation default).
    expires_at: Optional[datetime] = None
    is_ephemeral = False
    ttl_seconds: Optional[int] = None
    if expires_in is not None:
        if not isinstance(expires_in, int) or expires_in <= 0:
            raise SocialError(
                ErrorCode.InvalidInput, "expires_in must be a positive integer"
            )
        ttl_seconds = expires_in
    elif conv.default_message_ttl:
        ttl_seconds = conv.default_message_ttl
    if ttl_seconds:
        expires_at = _now() + timedelta(seconds=ttl_seconds)
        is_ephemeral = True

    message = EncryptedMessage(
        conversation_id=conversation_id,
        sender_id=sender_id,
        ciphertext=ciphertext,
        algorithm=algorithm,
        envelope=envelope,
        is_paid_content=is_paid_content,
        price_scrip=price_value,
        expires_at=expires_at,
        is_ephemeral=is_ephemeral,
    )
    session.add(message)
    await session.flush()

    for rid, info in resolved.items():
        session.add(
            EncryptedMessageKey(
                encrypted_message_id=message.id,
                recipient_id=rid,
                wrapped_key=info["wrapped_key"],
                header=info["header"],
                # Paid content stays locked until purchase; free content is
                # released immediately.
                released=not is_paid_content,
            )
        )

    # Bump conversation activity + unread counters for recipients.
    conv.last_message_at = _now()
    parts = await session.exec(
        select(ConversationParticipant).where(
            ConversationParticipant.conversation_id == conversation_id,
            ConversationParticipant.user_id != sender_id,
            ConversationParticipant.left_at == None,  # noqa: E711
        )
    )
    recipient_ids: List[int] = []
    for part in parts:
        part.unread_count += 1
        recipient_ids.append(part.user_id)

    if do_commit:
        await session.commit()
        await session.refresh(message)

    # Recipient notifications (content stays opaque — generic preview).
    try:
        from txwtf.core.notification import notify_direct_message

        sender = await session.get(User, sender_id)
        sender_username = sender.username if sender else "Unknown"
        preview = "🔒 Locked message" if is_paid_content else "🔐 Encrypted message"
        for recipient_id in recipient_ids:
            try:
                async with session.begin_nested():
                    await notify_direct_message(
                        session=session,
                        user_id=recipient_id,
                        sender_id=sender_id,
                        sender_username=sender_username,
                        conversation_id=conversation_id,
                        message_preview=preview,
                    )
            except Exception as exc:
                logger.warning(
                    "Failed to notify %s of encrypted DM: %s", recipient_id, exc
                )
        if do_commit:
            await session.commit()
    except Exception as exc:  # notifications must not void the send
        logger.warning("Encrypted DM notification pass failed: %s", exc)

    # Live-update ping for open conversations. The body stays opaque — the SPA
    # reloads and decrypts locally when it sees an encrypted-message event (it
    # never carries plaintext/ciphertext).
    try:
        from txwtf.core.events import (
            EventCategory,
            EventType,
            TxEvent,
            get_event_bus,
        )

        try:
            event_bus = get_event_bus()
        except RuntimeError:
            event_bus = None
        if event_bus is not None:
            await event_bus.publish(
                TxEvent(
                    event_type=EventType.DM_MESSAGE_SENT,
                    category=EventCategory.SOCIAL,
                    channel=f"social.dm.{conversation_id}",
                    data={
                        "conversation_id": conversation_id,
                        "is_group": conv.is_group,
                        "message": {
                            "id": message.id,
                            "sender_id": sender_id,
                            "is_encrypted": True,
                            "created_at": (
                                message.created_at.isoformat()
                                if message.created_at
                                else None
                            ),
                        },
                    },
                    user_id=sender_id,
                )
            )
    except Exception as exc:  # a failed ping must not void the send
        logger.warning("Encrypted DM event emit failed: %s", exc)

    logger.info("Sent encrypted DM %s in conversation %s", message.id, conversation_id)
    return message


def _serialize_message(
    message: EncryptedMessage,
    key_row: Optional[EncryptedMessageKey],
    *,
    is_sender: bool,
) -> Dict[str, Any]:
    locked = bool(message.is_paid_content) and not (
        is_sender or (key_row is not None and key_row.released)
    )
    out: Dict[str, Any] = {
        "id": message.id,
        "conversation_id": message.conversation_id,
        "sender_id": message.sender_id,
        "algorithm": message.algorithm,
        "envelope": message.envelope,
        "is_paid_content": message.is_paid_content,
        "price_scrip": (
            str(message.price_scrip) if message.price_scrip is not None else None
        ),
        "unlock_count": message.unlock_count,
        "is_ephemeral": message.is_ephemeral,
        "expires_at": (message.expires_at.isoformat() if message.expires_at else None),
        "reaction_count": message.reaction_count,
        "is_sender": is_sender,
        "locked": locked,
        "created_at": (message.created_at.isoformat() if message.created_at else None),
    }
    # The sender keeps their own plaintext locally, so no key row is stored for
    # them. Recipients receive the ciphertext plus their wrapped key/header only
    # once the key is released.
    if is_sender:
        out["ciphertext"] = message.ciphertext
        out["wrapped_key"] = None
        out["header"] = None
    elif key_row is not None and key_row.released:
        out["ciphertext"] = message.ciphertext
        out["wrapped_key"] = key_row.wrapped_key
        out["header"] = key_row.header
    else:
        out["ciphertext"] = None
        out["wrapped_key"] = None
        out["header"] = None
    return out


async def list_encrypted_messages(
    session: AsyncSession,
    conversation_id: int,
    user_id: int,
    *,
    limit: int = 50,
    before_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """List encrypted messages in a conversation for ``user_id``.

    Returns newest-first. Each entry carries the ciphertext plus the caller's
    wrapped key/header when released; paid content the caller has not unlocked
    is returned locked (no ciphertext/key).
    """
    await _verify_participant(session, conversation_id, user_id)

    if limit <= 0 or limit > 200:
        limit = 50

    stmt = select(EncryptedMessage).where(
        EncryptedMessage.conversation_id == conversation_id,
        EncryptedMessage.deleted == False,  # noqa: E712
    )
    if before_id is not None:
        stmt = stmt.where(EncryptedMessage.id < before_id)
    stmt = stmt.order_by(EncryptedMessage.id.desc()).limit(limit)

    messages = list(await session.exec(stmt))
    if not messages:
        return []

    msg_ids = [m.id for m in messages]
    key_rows = await session.exec(
        select(EncryptedMessageKey).where(
            EncryptedMessageKey.encrypted_message_id.in_(msg_ids),
            EncryptedMessageKey.recipient_id == user_id,
        )
    )
    keys_by_msg = {k.encrypted_message_id: k for k in key_rows}

    return [
        _serialize_message(m, keys_by_msg.get(m.id), is_sender=(m.sender_id == user_id))
        for m in messages
    ]


async def get_encrypted_message(
    session: AsyncSession, message_id: int
) -> EncryptedMessage:
    msg = (
        await session.exec(
            select(EncryptedMessage).where(
                EncryptedMessage.id == message_id,
                EncryptedMessage.deleted == False,  # noqa: E712
            )
        )
    ).first()
    if msg is None:
        raise E2EEError(ErrorCode.E2EEMessageNotFound, "Encrypted message not found")
    return msg


async def get_message_key(
    session: AsyncSession, message_id: int, user_id: int
) -> Dict[str, Any]:
    """Return the caller's wrapped key + header for a message, if released.

    Raises ``E2EEKeyNotReleased`` for paid content the caller has not unlocked.
    """
    message = await get_encrypted_message(session, message_id)
    await _verify_participant(session, message.conversation_id, user_id)

    if message.sender_id == user_id:
        # Sender has no stored key row (keeps plaintext locally).
        return {
            "message_id": message_id,
            "is_sender": True,
            "ciphertext": message.ciphertext,
            "wrapped_key": None,
            "header": None,
        }

    key_row = (
        await session.exec(
            select(EncryptedMessageKey).where(
                EncryptedMessageKey.encrypted_message_id == message_id,
                EncryptedMessageKey.recipient_id == user_id,
            )
        )
    ).first()
    if key_row is None:
        raise E2EEError(ErrorCode.E2EERecipientKeyMissing, "No key for this recipient")
    if not key_row.released:
        raise E2EEError(
            ErrorCode.E2EEKeyNotReleased, "Message is locked; unlock to access"
        )
    return {
        "message_id": message_id,
        "is_sender": False,
        "ciphertext": message.ciphertext,
        "wrapped_key": key_row.wrapped_key,
        "header": key_row.header,
    }


async def unlock_encrypted_message(
    session: AsyncSession,
    user_id: int,
    message_id: int,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Pay to unlock a paid encrypted DM, releasing the caller's wrapped key.

    Charges the message ``price_scrip`` from the buyer, routes a platform fee to
    the treasury and the net to the sender (mirroring plaintext ``unlock_dm``),
    then flips ``released`` on the buyer's key row so the body becomes readable.
    """
    from txwtf.core.scrip import (
        SCRIP_SYMBOL,
        ensure_scrip_currency,
        ensure_treasury_account,
        get_platform_fee_percent,
        platform_fee_amount,
        get_scrip_balance,
        _treasury_account_id,
        _user_scrip_account_id,
    )
    from txwtf.core.bank import Bank

    message = await get_encrypted_message(session, message_id)
    await _verify_participant(session, message.conversation_id, user_id)

    if (
        not message.is_paid_content
        or message.price_scrip is None
        or message.price_scrip <= 0
    ):
        raise SocialError(ErrorCode.InvalidInput, "Message is not paid content")
    if message.sender_id == user_id:
        raise SocialError(ErrorCode.InvalidInput, "Cannot unlock your own message")

    key_row = (
        await session.exec(
            select(EncryptedMessageKey).where(
                EncryptedMessageKey.encrypted_message_id == message_id,
                EncryptedMessageKey.recipient_id == user_id,
            )
        )
    ).first()
    if key_row is None:
        raise E2EEError(ErrorCode.E2EERecipientKeyMissing, "No key for this recipient")
    if key_row.released:
        # Idempotent: already unlocked.
        return {
            "message_id": message_id,
            "released": True,
            "wrapped_key": key_row.wrapped_key,
            "header": key_row.header,
            "ciphertext": message.ciphertext,
        }

    price = Decimal(str(message.price_scrip))
    await ensure_scrip_currency(session)
    await ensure_treasury_account(session)

    balance = await get_scrip_balance(session, user_id)
    if balance < price:
        raise SocialError(ErrorCode.InvalidInput, "Insufficient scrip balance")

    fee_percent = await get_platform_fee_percent(session, "dm_unlock")
    fee_amount = platform_fee_amount(price, fee_percent)
    if fee_amount < 0:
        fee_amount = Decimal("0")
    if fee_amount > price:
        fee_amount = price
    net_amount = price - fee_amount

    bank = Bank(session)
    buyer_acct = await _user_scrip_account_id(session, user_id)
    sender_acct = await _user_scrip_account_id(session, message.sender_id)
    if fee_amount > 0:
        treasury_acct = await _treasury_account_id(session)
        await bank.transfer(buyer_acct, treasury_acct, fee_amount, SCRIP_SYMBOL)
    if net_amount > 0:
        await bank.transfer(buyer_acct, sender_acct, net_amount, SCRIP_SYMBOL)

    key_row.released = True
    await session.exec(
        update(EncryptedMessage)
        .where(EncryptedMessage.id == message_id)
        .values(
            unlock_count=EncryptedMessage.unlock_count + 1,
            revenue_scrip=EncryptedMessage.revenue_scrip + net_amount,
        )
    )

    if do_commit:
        await session.commit()
        await session.refresh(key_row)
        await session.refresh(message)

    logger.info(
        "User %s unlocked encrypted DM %s for %s scrip (fee %s)",
        user_id,
        message_id,
        price,
        fee_amount,
    )
    return {
        "message_id": message_id,
        "released": True,
        "wrapped_key": key_row.wrapped_key,
        "header": key_row.header,
        "ciphertext": message.ciphertext,
        "amount_paid": str(price),
        "net_amount": str(net_amount),
    }
