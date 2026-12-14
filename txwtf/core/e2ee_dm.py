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

**Devices** (phase S3 of docs/roadmap/MULTI_DEVICE_E2EE.md). A key row is for
one device of its recipient (``recipient_device_id``, null meaning device 1),
and a ``dr-v2`` message also carries rows for the sender's own other devices
(``recipient_id`` = the sender). A device names itself on DM calls
(``device_id``); it must be a live device of the caller, and is marked seen.

- A ``dr-v2`` send must cover every active ``dr-v2`` device of the other
  participants and the sender's other active ``dr-v2`` devices. A participant
  with no ``dr-v2`` device gets a ``dr-v1`` key for device 1 (only device 1
  writes one) or is named in ``unreachable``. Anything else is refused with
  :class:`~txwtf.core.errors.E2EEDeviceMismatchError` (``missing``,
  ``extra``) and nothing is stored. ``dr-v1``/``grp-dr-v1`` sends keep the
  one-key-per-user rule, stored for device 1.
- Listing with ``device_id`` returns that device's row; without it, device 1's,
  presented in the row's own algorithm, so an old client sees its ``dr-v1``
  key in a ``dr-v2`` message as a plain ``dr-v1`` message.
- An unlock releases every row of the payer. Receipts (``delivered_at``,
  ``read_at``) are per row, so per device.
- ``rewrap-v2`` rows (:func:`add_rewrapped_keys`) let an account's device give
  its other devices the content key of a message the account can read.
"""

import logging
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional, Union

from sqlmodel import select, update
from sqlalchemy import func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core.codes import ErrorCode
from txwtf.core.dm_bridge import guest_conversation_ids, is_bridged
from txwtf.core.e2ee_keys import LEGACY_DEVICE_ID, get_device
from txwtf.core.errors import E2EEDeviceMismatchError, E2EEError, SocialError
from txwtf.core.model import (
    Conversation,
    ConversationParticipant,
    DirectMessage,
    E2EEDevice,
    EncryptedMessage,
    EncryptedMessageKey,
    User,
)

logger = logging.getLogger(__name__)

# Bound the ciphertext a client may store to keep a single opaque blob sane.
MAX_CIPHERTEXT_LEN = 262144  # 256 KiB of base64/framing

DR_V1 = "dr-v1"
DR_V2 = "dr-v2"
REWRAP_V2 = "rewrap-v2"

# Re-wrapped keys one call may add (D3: the last 1000 messages per
# conversation are re-wrapped at linking).
MAX_REWRAP_KEYS = 1000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _invalid(message: str) -> E2EEError:
    return E2EEError(ErrorCode.InvalidInput, message)


def _device_number(value: Any, what: str) -> int:
    # bool is an int in Python; true isn't a device id.
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise _invalid(f"{what} must be a positive integer.")
    return value


def _for_device(device_id: int):
    """Key rows for one device; null ``recipient_device_id`` is device 1."""
    if device_id == LEGACY_DEVICE_ID:
        return or_(
            EncryptedMessageKey.recipient_device_id == LEGACY_DEVICE_ID,
            EncryptedMessageKey.recipient_device_id.is_(None),
        )
    return EncryptedMessageKey.recipient_device_id == device_id


def _row_device(row: EncryptedMessageKey) -> int:
    return row.recipient_device_id or LEGACY_DEVICE_ID


def _speaks(device: E2EEDevice, protocol: str) -> bool:
    return protocol in (device.protocols or "").split(",")


async def _view_revoked(
    session: AsyncSession, user_id: int, device_id: Optional[int]
) -> bool:
    """Whether the implied device 1 view (no ``device_id``) is of a revoked
    device 1, whose rows are no longer served. A named device was already
    checked by :func:`touch_device`."""
    if device_id is not None:
        return False
    device = await get_device(session, user_id, LEGACY_DEVICE_ID)
    return device is not None and device.status == "revoked"


async def touch_device(
    session: AsyncSession, user_id: int, device_id: Optional[int]
) -> Optional[E2EEDevice]:
    """Check the device a DM call names, and record that it was seen.

    ``None`` (no device named) is device 1's view, as for old clients. A
    named device must be one of the caller's and not revoked. The caller
    commits.
    """
    if device_id is None:
        return None
    device_id = _device_number(device_id, "device_id")
    device = await get_device(session, user_id, device_id)
    if device is None or device.status == "revoked":
        raise E2EEError(ErrorCode.E2EEDeviceNotFound, "No such device.")
    device.last_seen_at = _now()
    session.add(device)
    return device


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
    content for the conversation. Idempotent. Both ways in (the encrypt
    route, and the first encrypted send) come here, so a conversation that
    reaches a Direct Connect hub is refused here (``E2EEConversationBridged``,
    txwtf.core.dm_bridge), and so is one with an active guest
    (``E2EEConversationHasGuest``: guests have no /e2ee routes, so one would
    be shut out). One encrypted before either stays so.

    With ``do_commit`` a cutover tells the participants
    (:func:`emit_conversation_encrypted`); without it, the caller does once
    it has committed.
    """
    await _verify_participant(session, conversation_id, user_id)
    conv = await _load_conversation(session, conversation_id)

    cut_over = not conv.is_encrypted
    if cut_over:
        if await is_bridged(session, conversation_id):
            raise E2EEError(
                ErrorCode.E2EEConversationBridged,
                "This conversation reaches a Direct Connect hub, whose users "
                "can't read end-to-end encrypted messages, so it can't be "
                "encrypted",
            )
        if conversation_id in await guest_conversation_ids(session, [conversation_id]):
            raise E2EEError(ErrorCode.E2EEConversationHasGuest, GUEST_REFUSAL)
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
        if cut_over:
            await emit_conversation_encrypted(session, conversation_id)
    return conv


GUEST_REFUSAL = (
    "Guests can't use end-to-end encryption, so a conversation with one "
    "can't be encrypted"
)


async def emit_conversation_encrypted(
    session: AsyncSession, conversation_id: int
) -> None:
    """Tell each active participant that the conversation is now encrypted
    (``social.dm_conversation_encrypted``), so an open client seals its next
    message instead of sending plaintext the server would refuse.

    Each gets it on their own ``events.user.<id>``, with ``target_user_ids``
    them alone, as call events go: the conversation's ``social.dm.<id>`` is a
    channel no client may subscribe to. It carries the conversation id and
    the flag, nothing else. A failed send doesn't undo the cutover; the
    client's next read of the conversation, or a refused send, tells it.
    """
    try:
        from txwtf.core.events import EventCategory, EventType, TxEvent, emit_event

        ids = (
            await session.exec(
                select(ConversationParticipant.user_id).where(
                    ConversationParticipant.conversation_id == conversation_id,
                    ConversationParticipant.left_at == None,  # noqa: E711
                )
            )
        ).all()
        for uid in ids:
            await emit_event(
                TxEvent(
                    event_type=EventType.DM_CONVERSATION_ENCRYPTED,
                    category=EventCategory.SOCIAL,
                    channel=f"events.user.{uid}",
                    user_id=uid,
                    target_user_ids=[uid],
                    data={"conversation_id": conversation_id, "is_encrypted": True},
                )
            )
    except Exception as exc:  # the event must not undo the cutover
        logger.warning(
            "conversation.encrypted event for %s failed: %s", conversation_id, exc
        )


def _key_fields(entry: Dict[str, Any]) -> Dict[str, Any]:
    wrapped = entry["wrapped_key"]
    if not wrapped or not isinstance(wrapped, str):
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial, "wrapped_key must be a string"
        )
    fields = {"wrapped_key": wrapped}
    for name in ("header", "envelope"):
        value = entry.get(name)
        if value is not None and not isinstance(value, str):
            raise E2EEError(
                ErrorCode.E2EEInvalidKeyMaterial, f"{name} must be a string"
            )
        fields[name] = value
    return fields


async def _v1_key_rows(
    session: AsyncSession,
    conversation_id: int,
    sender_id: int,
    recipient_keys: List[Dict[str, Any]],
    algorithm: str,
) -> List[Dict[str, Any]]:
    """Today's rule: one key per other active participant, for device 1."""
    expected = set(await _active_participant_ids(session, conversation_id))
    expected.discard(sender_id)

    resolved: Dict[int, Dict[str, Any]] = {}
    for entry in recipient_keys or []:
        if (
            not isinstance(entry, dict)
            or "recipient" not in entry
            or "wrapped_key" not in entry
        ):
            raise E2EEError(
                ErrorCode.E2EEInvalidKeyMaterial,
                "Each recipient key needs 'recipient' and 'wrapped_key'",
            )
        if entry.get("device_id") not in (None, LEGACY_DEVICE_ID):
            raise _invalid(f"A {algorithm} key is for device 1 only.")
        rid = await _resolve_user_id(session, entry["recipient"])
        fields = _key_fields(entry)
        resolved[rid] = {
            "recipient_id": rid,
            "recipient_device_id": LEGACY_DEVICE_ID,
            "algorithm": algorithm,
            "wrapped_key": fields["wrapped_key"],
            "header": fields["header"],
            "envelope": None,
        }

    if set(resolved.keys()) != expected:
        raise E2EEError(
            ErrorCode.E2EERecipientKeyMissing,
            "recipient_keys must cover exactly the other active participants",
        )
    return list(resolved.values())


async def _v2_key_rows(
    session: AsyncSession,
    conversation_id: int,
    sender_id: int,
    sending: E2EEDevice,
    recipient_keys: List[Dict[str, Any]],
    unreachable: List[int],
) -> List[Dict[str, Any]]:
    """Check a ``dr-v2`` send's keys against the devices (section 3.3).

    Required: a key for every active ``dr-v2`` device of every other active
    participant and of the sender (but the sending device). A participant
    with no such device needs a ``dr-v1`` key for device 1, or must be in
    ``unreachable``. Allowed besides: a ``dr-v1`` key for a participant's
    device 1 that speaks ``dr-v1``, when the sending device is device 1.
    """
    others = set(await _active_participant_ids(session, conversation_id))
    others.discard(sender_id)
    for uid in unreachable:
        if uid not in others:
            raise _invalid(f"unreachable user {uid} isn't another participant.")

    devices: Dict[int, Dict[int, E2EEDevice]] = {}
    for device in (
        await session.exec(
            select(E2EEDevice).where(
                E2EEDevice.user_id.in_(list(others | {sender_id})),
                E2EEDevice.status != "revoked",
            )
        )
    ).all():
        devices.setdefault(device.user_id, {})[device.device_id] = device

    def v2_devices(uid: int) -> List[int]:
        return sorted(
            d.device_id
            for d in devices.get(uid, {}).values()
            if d.status == "active" and _speaks(d, DR_V2)
        )

    required: Dict[tuple, str] = {}
    allowed: Dict[tuple, set] = {}
    for uid in others:
        v2 = v2_devices(uid)
        for did in v2:
            required[(uid, did)] = DR_V2
            allowed[(uid, did)] = {DR_V2}
        legacy = devices.get(uid, {}).get(LEGACY_DEVICE_ID)
        if (
            legacy is not None
            and _speaks(legacy, DR_V1)
            and sending.device_id == LEGACY_DEVICE_ID
        ):
            allowed.setdefault((uid, LEGACY_DEVICE_ID), set()).add(DR_V1)
        if not v2 and uid not in unreachable:
            required[(uid, LEGACY_DEVICE_ID)] = DR_V1
    for did in v2_devices(sender_id):
        if did != sending.device_id:
            required[(sender_id, did)] = DR_V2
            allowed[(sender_id, did)] = {DR_V2}

    rows: Dict[tuple, Dict[str, Any]] = {}
    extra: List[Dict[str, int]] = []
    for entry in recipient_keys or []:
        if not isinstance(entry, dict) or not {
            "recipient",
            "device_id",
            "wrapped_key",
        } <= set(entry):
            raise E2EEError(
                ErrorCode.E2EEInvalidKeyMaterial,
                "Each dr-v2 recipient key needs 'recipient', 'device_id' and "
                "'wrapped_key'",
            )
        uid = await _resolve_user_id(session, entry["recipient"])
        did = _device_number(entry["device_id"], "device_id")
        algorithm = entry.get("algorithm", DR_V2)
        if algorithm not in (DR_V1, DR_V2):
            raise _invalid("A key's algorithm in a dr-v2 message is dr-v2 or dr-v1.")
        if (uid, did) in rows:
            raise _invalid(f"Two keys for user {uid}'s device {did}.")
        fields = _key_fields(entry)
        rows[(uid, did)] = {
            "recipient_id": uid,
            "recipient_device_id": did,
            "algorithm": algorithm,
            "wrapped_key": fields["wrapped_key"],
            "header": fields["header"],
            "envelope": fields["envelope"] if algorithm == DR_V1 else None,
        }
        if algorithm not in allowed.get((uid, did), ()):
            extra.append({"user_id": uid, "device_id": did})

    bad = {(e["user_id"], e["device_id"]) for e in extra}
    missing = [
        {"user_id": uid, "device_id": did, "algorithm": algorithm}
        for (uid, did), algorithm in sorted(required.items())
        if (uid, did) not in rows or (uid, did) in bad
    ]
    if missing or extra:
        raise E2EEDeviceMismatchError(
            ErrorCode.E2EEDeviceMismatch,
            "recipient_keys don't match the participants' devices",
            missing=missing,
            extra=sorted(extra, key=lambda e: (e["user_id"], e["device_id"])),
        )
    return list(rows.values())


async def _sending_device(
    session: AsyncSession, sender_id: int, device_id: Optional[int]
) -> E2EEDevice:
    if device_id is None:
        raise _invalid("A dr-v2 send names its device (device_id or X-E2EE-Device).")
    device = await touch_device(session, sender_id, device_id)
    if device.status != "active" or not _speaks(device, DR_V2):
        raise _invalid(
            f"Device {device.device_id} can't send dr-v2: it must be active "
            "(on the account's signed device list) and speak dr-v2."
        )
    return device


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
    device_id: Optional[int] = None,
    unreachable: Optional[List[int]] = None,
    do_commit: bool = True,
) -> EncryptedMessage:
    """Send an end-to-end-encrypted direct message.

    ``ciphertext`` is the opaque, client-encrypted body. ``recipient_keys`` is a
    list of ``{"recipient": <id|username>, "wrapped_key": str, "header": str}``
    entries — one per *other* active participant — carrying the content key
    wrapped to that recipient's ratchet session. The set of recipients must
    exactly cover the other active participants.

    With ``algorithm="dr-v2"`` each entry also carries ``device_id`` and its
    own ``algorithm`` (``dr-v2``, or ``dr-v1`` with an ``envelope`` for a v1
    device 1), ``device_id`` names the sending device, and the keys must cover
    the devices as :func:`_v2_key_rows` says, or
    :class:`~txwtf.core.errors.E2EEDeviceMismatchError` is raised and nothing
    is stored. ``unreachable`` names participants with no ``dr-v2`` device who
    get nothing. Other algorithms are sent from device 1 (or an old client
    naming none).

    If the conversation is not yet encrypted and ``auto_encrypt`` is true it is
    cut over first (hiding legacy plaintext); otherwise
    ``E2EEConversationNotEncrypted`` is raised.

    Paid messages (``price_scrip`` > 0) store each recipient's wrapped key with
    ``released=False`` so the body stays locked until the recipient pays via
    :func:`unlock_encrypted_message`. The sender's own devices' keys are
    always released.
    """
    await _verify_participant(session, conversation_id, sender_id)
    conv = await _load_conversation(session, conversation_id)
    if price_scrip is not None:
        # A guest has no wallet, so it sells nothing (CALLS_AND_GUESTS.md).
        sender = await session.get(User, sender_id)
        if sender is not None and sender.is_guest:
            raise E2EEError(
                ErrorCode.GuestNotAllowed, "Guests can't send paid messages"
            )

    # As for a plaintext DM: in a 1:1 conversation, someone the other side
    # has blocked can read but not send (CALLS_AND_GUESTS.md section 2).
    from txwtf.core.social import _conversation_refused, blocked_in_conversation

    if await blocked_in_conversation(session, conversation_id, sender_id):
        raise _conversation_refused()

    cut_over = not conv.is_encrypted
    if cut_over:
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
    if not isinstance(recipient_keys, list):
        raise _invalid("recipient_keys must be a list.")

    if algorithm == DR_V2:
        if unreachable is not None and not isinstance(unreachable, list):
            raise _invalid("unreachable must be a list of user ids.")
        unreachable_ids = [
            _device_number(u, "unreachable user id") for u in unreachable or []
        ]
        sending = await _sending_device(session, sender_id, device_id)
        sender_device_id: Optional[int] = sending.device_id
        key_rows = await _v2_key_rows(
            session,
            conversation_id,
            sender_id,
            sending,
            recipient_keys,
            unreachable_ids,
        )
    else:
        if unreachable:
            raise _invalid("unreachable is for dr-v2 sends.")
        if device_id is not None:
            await touch_device(session, sender_id, device_id)
            if device_id != LEGACY_DEVICE_ID:
                # A v1 peer holds one session per sender account; a second
                # sending device would break it (section 8.2).
                raise _invalid(f"Only device 1 sends {algorithm}.")
        sender_device_id = device_id
        key_rows = await _v1_key_rows(
            session, conversation_id, sender_id, recipient_keys, algorithm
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
        sender_device_id=sender_device_id,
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

    for row in key_rows:
        session.add(
            EncryptedMessageKey(
                encrypted_message_id=message.id,
                # Paid content stays locked until purchase; free content, and
                # the sender's own devices' copies, are released immediately.
                released=not is_paid_content or row["recipient_id"] == sender_id,
                **row,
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
    if cut_over:
        await emit_conversation_encrypted(session, conversation_id)

    logger.info("Sent encrypted DM %s in conversation %s", message.id, conversation_id)
    return message


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def _serialize_message(
    message: EncryptedMessage,
    key_row: Optional[EncryptedMessageKey],
    *,
    is_sender: bool,
    device_id: Optional[int] = None,
    other_device_rows: bool = False,
    receipts: Optional[List[EncryptedMessageKey]] = None,
) -> Dict[str, Any]:
    """One message as the caller's device sees it.

    ``key_row`` is the row for that device (``device_id``, or device 1 when
    None). Without ``device_id`` the row is presented in its own algorithm
    and envelope, as an old client expects.
    """
    view_device = device_id or LEGACY_DEVICE_ID
    locked = bool(message.is_paid_content) and not (
        is_sender or (key_row is not None and key_row.released)
    )
    algorithm, envelope = message.algorithm, message.envelope
    if device_id is None and key_row is not None:
        algorithm = key_row.algorithm or algorithm
        if key_row.envelope is not None:
            envelope = key_row.envelope
    sent_from_here = is_sender and (
        (message.sender_device_id or LEGACY_DEVICE_ID) == view_device
    )
    out: Dict[str, Any] = {
        "id": message.id,
        "conversation_id": message.conversation_id,
        "sender_id": message.sender_id,
        "sender_device_id": message.sender_device_id,
        "algorithm": algorithm,
        "envelope": envelope,
        "key_algorithm": (
            (key_row.algorithm or message.algorithm) if key_row is not None else None
        ),
        "key_envelope": key_row.envelope if key_row is not None else None,
        "for_other_device": (
            key_row is None and other_device_rows and not sent_from_here
        ),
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
    # The sending device keeps its own plaintext locally; the sender's other
    # devices get a key row of their own (dr-v2). Recipients receive the
    # ciphertext plus their device's wrapped key/header only once released.
    if is_sender:
        out["ciphertext"] = message.ciphertext
        out["wrapped_key"] = key_row.wrapped_key if key_row is not None else None
        out["header"] = key_row.header if key_row is not None else None
        out["receipts"] = [
            {
                "user_id": r.recipient_id,
                "device_id": _row_device(r),
                "delivered_at": _iso(r.delivered_at),
                "read_at": _iso(r.read_at),
            }
            for r in receipts or []
        ]
    elif key_row is not None and key_row.released:
        out["ciphertext"] = message.ciphertext
        out["wrapped_key"] = key_row.wrapped_key
        out["header"] = key_row.header
    else:
        out["ciphertext"] = None
        out["wrapped_key"] = None
        out["header"] = None
    return out


def _mark_delivered(
    session: AsyncSession, row: Optional[EncryptedMessageKey], now: datetime
) -> bool:
    if row is None or not row.released or row.delivered_at is not None:
        return False
    row.delivered_at = now
    session.add(row)
    return True


async def list_encrypted_messages(
    session: AsyncSession,
    conversation_id: int,
    user_id: int,
    *,
    limit: int = 50,
    before_id: Optional[int] = None,
    device_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """List encrypted messages in a conversation for ``user_id``.

    Returns newest-first. Each entry carries the ciphertext plus the caller's
    wrapped key/header when released; paid content the caller has not unlocked
    is returned locked (no ciphertext/key).

    ``device_id`` picks the device whose rows are returned (device 1 when
    None). ``for_other_device`` is set when the message has keys only for the
    caller's other devices. Rows returned with their key are marked
    delivered; the sender's messages carry each recipient row's receipts.
    """
    await _verify_participant(session, conversation_id, user_id)
    await touch_device(session, user_id, device_id)
    view_device = device_id or LEGACY_DEVICE_ID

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
        if device_id is not None:
            await session.commit()
        return []

    msg_ids = [m.id for m in messages]
    sent_ids = [m.id for m in messages if m.sender_id == user_id]
    owner = EncryptedMessageKey.recipient_id == user_id
    if sent_ids:
        owner = or_(owner, EncryptedMessageKey.encrypted_message_id.in_(sent_ids))
    rows = (
        await session.exec(
            select(EncryptedMessageKey).where(
                EncryptedMessageKey.encrypted_message_id.in_(msg_ids), owner
            )
        )
    ).all()
    revoked_view = await _view_revoked(session, user_id, device_id)
    mine: Dict[int, EncryptedMessageKey] = {}
    others: set = set()
    receipts: Dict[int, List[EncryptedMessageKey]] = {}
    for row in rows:
        if row.recipient_id != user_id:
            receipts.setdefault(row.encrypted_message_id, []).append(row)
        elif _row_device(row) == view_device:
            if not revoked_view:
                mine[row.encrypted_message_id] = row
        else:
            others.add(row.encrypted_message_id)

    out = [
        _serialize_message(
            m,
            mine.get(m.id),
            is_sender=(m.sender_id == user_id),
            device_id=device_id,
            other_device_rows=m.id in others,
            receipts=receipts.get(m.id),
        )
        for m in messages
    ]
    now = _now()
    marked = [_mark_delivered(session, mine.get(m.id), now) for m in messages]
    if any(marked) or device_id is not None:
        await session.commit()
    return out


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


async def _caller_rows(
    session: AsyncSession, message_id: int, user_id: int
) -> List[EncryptedMessageKey]:
    return list(
        (
            await session.exec(
                select(EncryptedMessageKey).where(
                    EncryptedMessageKey.encrypted_message_id == message_id,
                    EncryptedMessageKey.recipient_id == user_id,
                )
            )
        ).all()
    )


def _row_for(
    rows: List[EncryptedMessageKey], device_id: Optional[int]
) -> Optional[EncryptedMessageKey]:
    view_device = device_id or LEGACY_DEVICE_ID
    for row in rows:
        if _row_device(row) == view_device:
            return row
    return None


def _key_out(
    message: EncryptedMessage,
    row: Optional[EncryptedMessageKey],
    device_id: Optional[int],
) -> Dict[str, Any]:
    """A row's algorithm and envelope, presented as for listing."""
    if row is None:
        return {"algorithm": message.algorithm, "envelope": message.envelope}
    if device_id is None:
        return {
            "algorithm": row.algorithm or message.algorithm,
            "envelope": row.envelope if row.envelope is not None else message.envelope,
        }
    return {
        "algorithm": message.algorithm,
        "envelope": message.envelope,
        "key_algorithm": row.algorithm or message.algorithm,
        "key_envelope": row.envelope,
    }


async def get_message_key(
    session: AsyncSession,
    message_id: int,
    user_id: int,
    *,
    device_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Return the caller's wrapped key + header for a message, if released.

    The key is the row for ``device_id`` (device 1 when None). Raises
    ``E2EEKeyNotReleased`` for paid content the caller has not unlocked.
    """
    message = await get_encrypted_message(session, message_id)
    await _verify_participant(session, message.conversation_id, user_id)
    await touch_device(session, user_id, device_id)
    rows = await _caller_rows(session, message_id, user_id)
    key_row = _row_for(rows, device_id)
    if await _view_revoked(session, user_id, device_id):
        key_row = None

    if message.sender_id == user_id:
        # The sending device keeps its plaintext; the sender's other devices
        # may have a row of their own.
        if device_id is not None:
            await session.commit()
        return dict(
            _key_out(message, key_row, device_id),
            message_id=message_id,
            is_sender=True,
            sender_device_id=message.sender_device_id,
            ciphertext=message.ciphertext,
            wrapped_key=key_row.wrapped_key if key_row is not None else None,
            header=key_row.header if key_row is not None else None,
        )

    if key_row is None:
        if rows:
            raise E2EEError(
                ErrorCode.E2EERecipientKeyMissing,
                "This message has keys only for the caller's other devices",
            )
        raise E2EEError(ErrorCode.E2EERecipientKeyMissing, "No key for this recipient")
    if not key_row.released:
        raise E2EEError(
            ErrorCode.E2EEKeyNotReleased, "Message is locked; unlock to access"
        )
    if _mark_delivered(session, key_row, _now()) or device_id is not None:
        await session.commit()
    return dict(
        _key_out(message, key_row, device_id),
        message_id=message_id,
        is_sender=False,
        sender_device_id=message.sender_device_id,
        ciphertext=message.ciphertext,
        wrapped_key=key_row.wrapped_key,
        header=key_row.header,
    )


async def unlock_encrypted_message(
    session: AsyncSession,
    user_id: int,
    message_id: int,
    do_commit: bool = True,
    *,
    device_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Pay to unlock a paid encrypted DM, releasing the caller's wrapped keys.

    Charges the message ``price_scrip`` from the buyer, routes a platform fee to
    the treasury and the net to the sender (mirroring plaintext ``unlock_dm``),
    then flips ``released`` on every one of the buyer's key rows, all
    devices, so the body becomes readable. The key returned is the row for
    ``device_id`` (device 1 when None), or none if that device has no row.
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
    await touch_device(session, user_id, device_id)

    if (
        not message.is_paid_content
        or message.price_scrip is None
        or message.price_scrip <= 0
    ):
        raise SocialError(ErrorCode.InvalidInput, "Message is not paid content")
    if message.sender_id == user_id:
        raise SocialError(ErrorCode.InvalidInput, "Cannot unlock your own message")

    rows = await _caller_rows(session, message_id, user_id)
    if not rows:
        raise E2EEError(ErrorCode.E2EERecipientKeyMissing, "No key for this recipient")
    key_row = _row_for(rows, device_id)
    if await _view_revoked(session, user_id, device_id):
        key_row = None

    def _result(**extra) -> Dict[str, Any]:
        return dict(
            message_id=message_id,
            released=True,
            device_id=device_id or LEGACY_DEVICE_ID,
            wrapped_key=key_row.wrapped_key if key_row is not None else None,
            header=key_row.header if key_row is not None else None,
            ciphertext=message.ciphertext,
            **extra,
        )

    if any(r.released for r in rows):
        # Idempotent: already paid. A row added since (another device's)
        # is released with the rest.
        for row in rows:
            if not row.released:
                row.released = True
                session.add(row)
        if do_commit:
            await session.commit()
        return _result()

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

    for row in rows:
        row.released = True
        session.add(row)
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
        for row in rows:
            await session.refresh(row)
        await session.refresh(message)

    logger.info(
        "User %s unlocked encrypted DM %s for %s scrip (fee %s)",
        user_id,
        message_id,
        price,
        fee_amount,
    )
    return _result(amount_paid=str(price), net_amount=str(net_amount))


async def mark_encrypted_messages_read(
    session: AsyncSession,
    conversation_id: int,
    user_id: int,
    *,
    device_id: Optional[int] = None,
    up_to_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Read receipts for one device (device 1 when None).

    Sets ``read_at`` (and ``delivered_at``, if unset) on that device's
    released rows in the conversation, up to message ``up_to_id`` when given.
    The conversation's unread count stays per user
    (``POST /social/dm/conversations/{id}/read``).
    """
    await _verify_participant(session, conversation_id, user_id)
    await touch_device(session, user_id, device_id)
    if up_to_id is not None:
        up_to_id = _device_number(up_to_id, "up_to_id")
    view_device = device_id or LEGACY_DEVICE_ID

    in_conversation = select(EncryptedMessage.id).where(
        EncryptedMessage.conversation_id == conversation_id
    )
    if up_to_id is not None:
        in_conversation = in_conversation.where(EncryptedMessage.id <= up_to_id)
    now = _now()
    result = await session.exec(
        update(EncryptedMessageKey)
        .where(
            EncryptedMessageKey.encrypted_message_id.in_(in_conversation),
            EncryptedMessageKey.recipient_id == user_id,
            _for_device(view_device),
            EncryptedMessageKey.released == True,  # noqa: E712
            EncryptedMessageKey.read_at.is_(None),
        )
        .values(
            read_at=now,
            delivered_at=func.coalesce(EncryptedMessageKey.delivered_at, now),
        )
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return {
        "conversation_id": conversation_id,
        "device_id": view_device,
        "marked": result.rowcount,
    }


async def add_rewrapped_keys(
    session: AsyncSession,
    user_id: int,
    keys: List[Dict[str, Any]],
    *,
    device_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Add ``rewrap-v2`` key rows for the caller's own devices (sections 6, 8.2).

    Each entry is ``{"message_id", "device_id", "wrapped_key", "header"?}``:
    the message's content key boxed by one of the caller's devices
    (``device_id`` of the call, if named) for another. The rows are always
    the caller's own, so only the caller's devices can get one. Refused,
    with nothing stored, unless:

    - the target is an active ``dr-v2`` device of the caller;
    - the caller is a participant who can read the message: its sender, or
      the holder of a released key row (a paid message once unlocked);
    - the message isn't a disappearing one.

    A device that already has a row for a message keeps it; that entry is
    returned in ``skipped``.
    """
    await touch_device(session, user_id, device_id)
    if not isinstance(keys, list) or not keys:
        raise _invalid("keys must be a non-empty list.")
    if len(keys) > MAX_REWRAP_KEYS:
        raise _invalid(f"At most {MAX_REWRAP_KEYS} keys per call.")

    devices = {
        d.device_id: d
        for d in (
            await session.exec(select(E2EEDevice).where(E2EEDevice.user_id == user_id))
        ).all()
    }
    entries: Dict[tuple, Dict[str, Any]] = {}
    for entry in keys:
        if not isinstance(entry, dict) or not {
            "message_id",
            "device_id",
            "wrapped_key",
        } <= set(entry):
            raise E2EEError(
                ErrorCode.E2EEInvalidKeyMaterial,
                "Each key needs 'message_id', 'device_id' and 'wrapped_key'",
            )
        message_id = _device_number(entry["message_id"], "message_id")
        target = _device_number(entry["device_id"], "device_id")
        if (message_id, target) in entries:
            raise _invalid(f"Two keys for message {message_id}, device {target}.")
        device = devices.get(target)
        if device is None or device.status == "revoked":
            raise E2EEError(ErrorCode.E2EEDeviceNotFound, f"No device {target}.")
        if device.status != "active" or not _speaks(device, DR_V2):
            raise _invalid(
                f"Device {target} can't take re-wrapped keys: it must be "
                "active and speak dr-v2."
            )
        fields = _key_fields(entry)
        entries[(message_id, target)] = {
            "wrapped_key": fields["wrapped_key"],
            "header": fields["header"],
        }

    message_ids = sorted({m for m, _ in entries})
    messages = {
        m.id: m
        for m in (
            await session.exec(
                select(EncryptedMessage).where(
                    EncryptedMessage.id.in_(message_ids),
                    EncryptedMessage.deleted == False,  # noqa: E712
                )
            )
        ).all()
    }
    rows: Dict[int, List[EncryptedMessageKey]] = {}
    for row in (
        await session.exec(
            select(EncryptedMessageKey).where(
                EncryptedMessageKey.encrypted_message_id.in_(message_ids),
                EncryptedMessageKey.recipient_id == user_id,
            )
        )
    ).all():
        rows.setdefault(row.encrypted_message_id, []).append(row)

    checked_conversations: set = set()
    for message_id in message_ids:
        message = messages.get(message_id)
        if message is None:
            raise E2EEError(ErrorCode.E2EEMessageNotFound, f"No message {message_id}.")
        if message.conversation_id not in checked_conversations:
            await _verify_participant(session, message.conversation_id, user_id)
            checked_conversations.add(message.conversation_id)
        if message.is_ephemeral:
            raise _invalid(
                f"Message {message_id} is a disappearing message; those are "
                "never re-wrapped."
            )
        if message.sender_id == user_id:
            continue
        own = rows.get(message_id, [])
        if not any(r.released for r in own):
            if own:
                raise E2EEError(
                    ErrorCode.E2EEKeyNotReleased,
                    f"Message {message_id} is locked; unlock it first.",
                )
            raise E2EEError(
                ErrorCode.E2EERecipientKeyMissing,
                f"The caller holds no key for message {message_id}.",
            )

    added, skipped = [], []
    for (message_id, target), fields in sorted(entries.items()):
        item = {"message_id": message_id, "device_id": target}
        if any(_row_device(r) == target for r in rows.get(message_id, [])):
            skipped.append(item)
            continue
        session.add(
            EncryptedMessageKey(
                encrypted_message_id=message_id,
                recipient_id=user_id,
                recipient_device_id=target,
                algorithm=REWRAP_V2,
                released=True,
                **fields,
            )
        )
        added.append(item)
    await session.commit()
    return {"added": added, "skipped": skipped}
