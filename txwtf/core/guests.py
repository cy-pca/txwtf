"""Guest accounts (C1a of docs/roadmap/CALLS_AND_GUESTS.md).

A guest is a ``User`` row for someone with no account here, made when a client
proves it holds an Ed25519 device key:

1. ``POST /guest/challenge`` hands out 32 random bytes, base64url, that live
   :data:`CHALLENGE_TTL_SECONDS` and are good for one sign-in. They are kept as
   ``/ws/ticket``'s tickets are: in the shared Redis when there is one
   (``SET EX``, then ``GETDEL``), else in this process.
2. ``POST /guest/login`` takes the device key and an Ed25519 signature over
   :func:`signed_message`: ``"txwtf-guest-v1\\0"``, this instance's base URL, a
   NUL, and the challenge as it was handed out (its base64url text). A valid
   one gets a session like ``POST /user/login``'s, for at most
   :data:`txwtf.core.defaults.GUESTS_SESSION_HOURS`.

The same key is always the same guest here: the row is found by
``User.guest_key``. Its id (:func:`guest_id`) is a BLAKE2b keyed with this
instance's secret salt (``guests.salt``), so it says nothing about the key to
another instance. A sublevels hub signs its NMDC clients in by their relay
client id instead (``POST /guest/login/hub``, ``hub:<client id>``).

A guest has no usable password (``!guest``) and a ``.invalid`` email, as
fed_auth's shadow accounts have, and it is in the ``guests`` group only. Routes
refuse a guest session outside ``txwtf.api.guests.GUEST_ROUTES``.

A guest that signs in to an account may be merged into it
(:func:`merge_guest`): its conversations and blocks move to the account, and
the guest is removed. A guest unused for ``guests.idle_days`` is removed by the
idle job (:func:`remove_idle_guests`). Only rows with ``is_guest`` are ever
removed; there is still no delete for accounts.
"""

import base64
import binascii
import hashlib
import json
import logging
import re
import secrets
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlalchemy import delete as sa_delete
from sqlalchemy import or_, update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlmodel import SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.codes import ErrorCode, PermissionGroups, SystemLogEventCode
from txwtf.core.defaults import (
    GUESTS_ENABLED,
    GUESTS_GROUP_DESCRIPTION,
    GUESTS_GROUP_NAME,
    GUESTS_IDLE_DAYS,
    GUESTS_OFFER_MERGE_ON_SIGNIN,
    GUESTS_SESSION_HOURS,
    GUESTS_SETTINGS_GROUP,
)
from txwtf.core.errors import GuestError, SettingsError
from txwtf.core.model import (
    AuthorizedSession,
    Call,
    CallMember,
    Conversation,
    ConversationParticipant,
    DirectMessage,
    DMAttachment,
    DMReaction,
    DMUnlock,
    EncryptedMessage,
    EncryptedMessageKey,
    Group,
    GroupAssociation,
    User,
    UserBlock,
)

logger = logging.getLogger(__name__)

#: What a guest's signature starts with, so a device key's signature over a
#: guest challenge can't be taken for anything else.
SIGN_CONTEXT = b"txwtf-guest-v1\0"

CHALLENGE_TTL_SECONDS = 60
_CHALLENGE_BYTES = 32
_MAX_CHALLENGE_LENGTH = 64
_CHALLENGE_KEY_PREFIX = "txwtf:guest:challenge:"
#: A bound on the process-local map, as for WebSocket tickets.
MAX_LOCAL_CHALLENGES = 50_000

#: ``guest_key`` of a hub's NMDC guest: this, then its relay client id.
HUB_KEY_PREFIX = "hub:"
_HUB_CLIENT_ID = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")

#: BLAKE2b personalization for guest ids.
_ID_PERSON = b"txwtf-guests"
#: Hex digits of the id in a guest's username, then more on a clash.
_USERNAME_HEX = (12, 16, 24, 32)

GUEST_PASSWORD = "!guest"
GUEST_EMAIL_DOMAIN = "guest.invalid"

_B64URL = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


async def _read_setting(session: AsyncSession, key: str) -> Optional[str]:
    from txwtf.core import get_setting

    try:
        return await get_setting(
            session, GUESTS_SETTINGS_GROUP, key, check_ownership=False
        )
    except SettingsError:
        return None


def _as_bool(raw: Optional[str], default: bool) -> bool:
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _as_int(raw: Optional[str], default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(str(raw).strip()))
    except (TypeError, ValueError):
        return default


async def guests_enabled(session: AsyncSession) -> bool:
    """``guests.enabled``: guest sign-in at all (default on)."""
    return _as_bool(await _read_setting(session, "enabled"), GUESTS_ENABLED)


async def offer_merge_on_signin(session: AsyncSession) -> bool:
    """``guests.offer_merge_on_signin`` (default on)."""
    return _as_bool(
        await _read_setting(session, "offer_merge_on_signin"),
        GUESTS_OFFER_MERGE_ON_SIGNIN,
    )


async def idle_days(session: AsyncSession) -> int:
    """``guests.idle_days``: days unused before the idle job removes a guest."""
    return _as_int(await _read_setting(session, "idle_days"), GUESTS_IDLE_DAYS)


async def guest_salt(session: AsyncSession) -> bytes:
    """The instance's secret guest salt (``guests.salt``), made on first use.

    Startup makes it (:func:`ensure_guest_setup`), so first use is normally
    then. Should two workers race to make it, both read back whichever value
    was stored last before using it, so every guest id comes from one salt.
    """
    raw = await _read_setting(session, "salt")
    if raw:
        try:
            return bytes.fromhex(raw)
        except ValueError:
            logger.error("guests.salt is not hex; making a new one")
    from txwtf.core import set_setting
    from txwtf.core.content_retention import _as_root

    with _as_root(session):
        await set_setting(
            session, GUESTS_SETTINGS_GROUP, "salt", secrets.token_bytes(32).hex()
        )
    return bytes.fromhex(await _read_setting(session, "salt"))


def guest_id(salt: bytes, key_material: bytes) -> str:
    """``g`` and the first 16 bytes, in hex, of BLAKE2b over the key.

    BLAKE2b is keyed with the instance's salt and personalized with
    ``txwtf-guests``; the digest is the full 64 bytes, of which the first 16
    are kept. ``key_material`` is the 32-byte device key, or the UTF-8 of
    ``hub:<client id>``.
    """
    digest = hashlib.blake2b(key_material, key=salt, person=_ID_PERSON).digest()
    return "g" + digest[:16].hex()


def key_material(guest_key: str) -> bytes:
    """What :func:`guest_id` hashes for a stored ``User.guest_key``."""
    if guest_key.startswith(HUB_KEY_PREFIX):
        return guest_key.encode("utf-8")
    return b64url_decode(guest_key)


async def guest_id_for(session: AsyncSession, user: User) -> Optional[str]:
    """A guest row's id, or None for an account."""
    if not user.is_guest or not user.guest_key:
        return None
    return guest_id(await guest_salt(session), key_material(user.guest_key))


# ---------------------------------------------------------------------------
# Encoding and the signature
# ---------------------------------------------------------------------------


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: Any) -> bytes:
    """Decode base64url with or without padding; ValueError if it isn't."""
    if not isinstance(text, str) or not _B64URL.match(text):
        raise ValueError("not base64url")
    stripped = text.rstrip("=")
    try:
        return base64.urlsafe_b64decode(stripped + "=" * (-len(stripped) % 4))
    except (binascii.Error, ValueError) as exc:
        raise ValueError("not base64url") from exc


def signed_message(base_url: str, challenge: str) -> bytes:
    """The bytes a guest signs: context, base URL, NUL, the challenge text."""
    return (
        SIGN_CONTEXT
        + base_url.encode("utf-8")
        + b"\0"
        + challenge.encode("ascii", errors="strict")
    )


# Ed25519 (RFC 8032) constants, for the checks libsodium makes and OpenSSL
# doesn't: OpenSSL accepts a small-order public key, so the identity point
# "verifies" a trivial signature over any message.
_P = 2**255 - 19
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)
_L = 2**252 + 27742317777372353535851937790883648493


def _decode_point(encoded: bytes) -> Optional[Tuple[int, int]]:
    """An Edwards point from its 32-byte encoding, or None if the encoding
    isn't canonical (y >= p, or x = 0 with the sign bit set) or isn't a point.
    """
    if len(encoded) != 32:
        return None
    y = int.from_bytes(encoded, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    if x2 == 0:
        return None if sign else (0, y)
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x, y


def _add(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    (x1, y1), (x2, y2) = a, b
    t = _D * x1 * x2 * y1 * y2 % _P
    x3 = (x1 * y2 + x2 * y1) * pow(1 + t, _P - 2, _P) % _P
    y3 = (y1 * y2 + x1 * x2) * pow(1 - t, _P - 2, _P) % _P
    return x3, y3


def _has_small_order(point: Tuple[int, int]) -> bool:
    """Whether 8 times the point is the identity (its order divides 8)."""
    for _ in range(3):
        point = _add(point, point)
    return point == (0, 1)


def strict_ed25519(device_key: bytes, signature: bytes) -> bool:
    """libsodium's extra checks on a public key and a signature: both points
    canonical and not of small order, and S below the group order."""
    if len(device_key) != 32 or len(signature) != 64:
        return False
    for encoded in (device_key, signature[:32]):
        point = _decode_point(encoded)
        if point is None or _has_small_order(point):
            return False
    return int.from_bytes(signature[32:], "little") < _L


def verify_signature(device_key: bytes, signature: bytes, message: bytes) -> bool:
    if not strict_ed25519(device_key, signature):
        return False
    try:
        Ed25519PublicKey.from_public_bytes(device_key).verify(signature, message)
    except (InvalidSignature, ValueError):
        return False
    return True


async def instance_base_url(session: AsyncSession) -> str:
    """This instance's base URL: the OIDC issuer, ``https://<home domain>``.

    The token's ``iss`` (C1e) is the same URL, so a guest signs exactly what a
    call token names as its issuer.
    """
    from txwtf.core.oidc import oidc_issuer

    return await oidc_issuer(session)


# ---------------------------------------------------------------------------
# Challenges
# ---------------------------------------------------------------------------


def _challenge_key(challenge: str) -> str:
    return _CHALLENGE_KEY_PREFIX + hashlib.sha256(challenge.encode()).hexdigest()


class GuestChallengeStoreFull(Exception):
    """The process-local challenge map is at :data:`MAX_LOCAL_CHALLENGES`."""


class GuestChallengeStore:
    """Single-use challenges, in Redis when shared and else in this process.

    Like :class:`txwtf.core.ws_ticket.WsTicketStore`: only a SHA-256 of a
    challenge is a key, a Redis write that fails falls back to this process,
    and redeeming is atomic either way, so a challenge is never good twice.
    """

    def __init__(
        self,
        redis=None,
        ttl_seconds: int = CHALLENGE_TTL_SECONDS,
        clock: Callable[[], float] = time.time,
    ):
        self._redis_override = redis
        self.ttl_seconds = int(ttl_seconds)
        self._clock = clock
        self._local: "OrderedDict[str, float]" = OrderedDict()

    def _redis(self):
        if self._redis_override is not None:
            return self._redis_override
        from txwtf.core.ws_ticket import shared_redis_client

        return shared_redis_client()

    def _sweep_local(self, now: float) -> None:
        while self._local:
            key, expires_at = next(iter(self._local.items()))
            if expires_at > now:
                break
            self._local.pop(key, None)

    async def issue(self) -> str:
        challenge = b64url_encode(secrets.token_bytes(_CHALLENGE_BYTES))
        key = _challenge_key(challenge)
        now = self._clock()
        expires_at = now + self.ttl_seconds
        client = self._redis()
        if client is not None:
            try:
                await client.set(
                    key,
                    json.dumps({"expires_at": expires_at}),
                    ex=self.ttl_seconds,
                    nx=True,
                )
                return challenge
            except Exception as exc:
                logger.warning(
                    "Guest challenge store: Redis write failed (%s); keeping "
                    "the challenge in this process",
                    type(exc).__name__,
                )
        self._sweep_local(now)
        if len(self._local) >= MAX_LOCAL_CHALLENGES:
            raise GuestChallengeStoreFull()
        self._local[key] = expires_at
        return challenge

    async def consume(self, challenge: Any) -> bool:
        """Redeem a challenge: True once, if it was issued and is unexpired."""
        if not isinstance(challenge, str) or not (
            0 < len(challenge) <= _MAX_CHALLENGE_LENGTH
        ):
            return False
        key = _challenge_key(challenge)
        now = self._clock()
        expires_at = self._local.pop(key, None)
        if expires_at is None:
            client = self._redis()
            if client is None:
                return False
            try:
                raw = await client.getdel(key)
            except Exception as exc:
                logger.warning(
                    "Guest challenge store: Redis read failed (%s); refusing",
                    type(exc).__name__,
                )
                return False
            if raw is None:
                return False
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            try:
                expires_at = float(json.loads(raw)["expires_at"])
            except (ValueError, KeyError, TypeError):
                return False
        return expires_at > now


_challenge_store: Optional[GuestChallengeStore] = None


def get_challenge_store() -> GuestChallengeStore:
    global _challenge_store
    if _challenge_store is None:
        _challenge_store = GuestChallengeStore()
    return _challenge_store


def set_challenge_store(store: Optional[GuestChallengeStore]) -> None:
    """Replace the process's store (tests)."""
    global _challenge_store
    _challenge_store = store


# ---------------------------------------------------------------------------
# The guests group
# ---------------------------------------------------------------------------


async def get_guest_group(session: AsyncSession) -> Group:
    """The guests group, made with ``PermissionGroups.guest`` if missing.

    It is found by the id stored in ``guests.group_id``, never by its name, so
    a group an admin happened to name ``guests`` can't become it. As
    :func:`txwtf.core.get_default_group` does for the default group, codes
    added to ``PermissionGroups.guest`` by an upgrade are added to the group.
    """
    from txwtf.core import (
        _add_group_permission,
        _get_group_permissions,
        create_system_object,
        log_system_change,
        set_setting,
    )
    from txwtf.core.content_retention import _as_root

    group = None
    raw = await _read_setting(session, "group_id")
    if raw and raw.strip().isdigit():
        group = await session.get(Group, int(raw))
    if group is not None:
        existing = await _get_group_permissions(session, group.id)
        missing = [p for p in PermissionGroups.guest if p not in existing]
        if missing:
            await _add_group_permission(session, group.id, missing)
        return group

    name, n = GUESTS_GROUP_NAME, 1
    while (await session.exec(select(Group.id).where(Group.name == name))).first():
        n += 1
        name = "{}-{}".format(GUESTS_GROUP_NAME, n)
    group = await create_system_object(
        session,
        Group,
        name=name,
        desc=GUESTS_GROUP_DESCRIPTION,
        creator_user_id=0,
    )
    await session.refresh(group)
    await _add_group_permission(session, group.id, list(PermissionGroups.guest))
    with _as_root(session):
        await set_setting(session, GUESTS_SETTINGS_GROUP, "group_id", str(group.id))
    await log_system_change(
        session,
        SystemLogEventCode.GroupCreate,
        "creating guest group {} [{}]".format(group.name, group.id),
    )
    return group


async def ensure_guest_setup(session: AsyncSession) -> None:
    """At startup: the guests group and the salt, so neither races later."""
    await get_guest_group(session)
    await guest_salt(session)


# ---------------------------------------------------------------------------
# Guest rows
# ---------------------------------------------------------------------------


async def get_guest_by_key(session: AsyncSession, guest_key: str) -> Optional[User]:
    return (await session.exec(select(User).where(User.guest_key == guest_key))).first()


async def _free_username(session: AsyncSession, gid: str) -> str:
    for digits in _USERNAME_HEX:
        candidate = "guest-" + gid[1 : 1 + digits]
        taken = (
            await session.exec(select(User.id).where(User.username == candidate))
        ).first()
        if taken is None:
            return candidate
    raise GuestError(ErrorCode.GuestLoginRefused, "No free guest username")


async def create_guest(
    session: AsyncSession, guest_key: str, request: Optional[Any] = None
) -> User:
    """Make the guest row for ``guest_key`` (or return it if a racing sign-in
    made it first). Commits."""
    from txwtf.core import log_system_change

    gid = guest_id(await guest_salt(session), key_material(guest_key))
    username = await _free_username(session, gid)
    now = datetime.now(timezone.utc)
    user = User(
        username=username,
        email="{}@{}".format(username, GUEST_EMAIL_DOMAIN),
        # Not a hash of anything: no password verifies against it, and
        # execute_login refuses guests outright anyway.
        password=GUEST_PASSWORD,
        name="guest-" + gid[1:5],
        email_verified=False,
        enabled=True,
        is_guest=True,
        guest_key=guest_key,
        guest_seen=now,
    )
    group = await get_guest_group(session)
    session.add(user)
    try:
        await session.flush()
        session.add(GroupAssociation(group_id=group.id, user_id=user.id))
        await session.commit()
    except IntegrityError:
        # Two sign-ins with the same new key: the other made the row.
        await session.rollback()
        existing = await get_guest_by_key(session, guest_key)
        if existing is None:
            raise
        return existing
    await session.refresh(user)
    await log_system_change(
        session,
        SystemLogEventCode.GuestCreated,
        "created guest {} [{}]".format(user.username, user.id),
        request,
        now,
        user.id,
    )
    return user


async def sign_in_guest(
    session: AsyncSession,
    guest_key: str,
    jwt_secret: str,
    jwt_algorithm: str,
    request: Optional[Any] = None,
    expire_delta: Optional[timedelta] = None,
    before_create: Optional[Callable[[], Any]] = None,
) -> Tuple[User, Dict[str, Any]]:
    """Find or make the guest for ``guest_key`` and launch its session.

    ``before_create`` is awaited before a new row is made, and may raise to
    refuse it (the per-address ``guest_create`` limit).
    """
    from txwtf.core import authorized_session_launch

    user = await get_guest_by_key(session, guest_key)
    if user is None:
        if before_create is not None:
            await before_create()
        user = await create_guest(session, guest_key, request)
    if not user.is_guest:
        # A guest_key on an account would be a bug; never sign in as it.
        raise GuestError(ErrorCode.GuestLoginRefused, "Guest sign-in refused")
    if not user.enabled:
        raise GuestError(ErrorCode.DisabledUser, "This guest is disabled")

    longest = timedelta(hours=GUESTS_SESSION_HOURS)
    if expire_delta is None or expire_delta <= timedelta(0) or expire_delta > longest:
        expire_delta = longest
    now = datetime.now(timezone.utc)
    user.guest_seen = now
    user.last_login = now
    session.add(user)
    await session.commit()
    payload = await authorized_session_launch(
        session, user.id, jwt_secret, jwt_algorithm, request, expire_delta, now
    )
    await session.refresh(user)
    return user, payload


async def device_key_login(
    session: AsyncSession,
    device_key: str,
    challenge: str,
    signature: str,
    jwt_secret: str,
    jwt_algorithm: str,
    request: Optional[Any] = None,
    expire_delta: Optional[timedelta] = None,
    store: Optional[GuestChallengeStore] = None,
    before_create: Optional[Callable[[], Any]] = None,
) -> Tuple[User, Dict[str, Any]]:
    """``POST /guest/login``: check the challenge and signature, then sign in.

    The challenge is spent before the signature is checked, so a wrong
    signature costs the caller a new challenge. Every refusal is the same
    ``GuestLoginRefused``.
    """
    refused = GuestError(ErrorCode.GuestLoginRefused, "Guest sign-in refused")
    if not await guests_enabled(session):
        raise GuestError(ErrorCode.GuestsDisabled, "Guest sign-in is off here")
    try:
        key_bytes = b64url_decode(device_key)
        sig_bytes = b64url_decode(signature)
    except ValueError:
        raise refused
    if len(key_bytes) != 32 or len(sig_bytes) != 64:
        raise refused
    store = store or get_challenge_store()
    if not await store.consume(challenge):
        raise refused
    message = signed_message(await instance_base_url(session), challenge)
    if not verify_signature(key_bytes, sig_bytes, message):
        raise refused
    return await sign_in_guest(
        session,
        b64url_encode(key_bytes),
        jwt_secret,
        jwt_algorithm,
        request,
        expire_delta,
        before_create,
    )


async def hub_login(
    session: AsyncSession,
    client_id: str,
    jwt_secret: str,
    jwt_algorithm: str,
    request: Optional[Any] = None,
    expire_delta: Optional[timedelta] = None,
    before_create: Optional[Callable[[], Any]] = None,
) -> Tuple[User, Dict[str, Any]]:
    """``POST /guest/login/hub``: the guest keyed by ``hub:<client_id>``.

    The caller has already been checked for ``GuestLoginAsHub``.
    """
    if not await guests_enabled(session):
        raise GuestError(ErrorCode.GuestsDisabled, "Guest sign-in is off here")
    if not isinstance(client_id, str) or not _HUB_CLIENT_ID.match(client_id):
        raise GuestError(ErrorCode.InvalidInput, "Invalid client id")
    return await sign_in_guest(
        session,
        HUB_KEY_PREFIX + client_id,
        jwt_secret,
        jwt_algorithm,
        request,
        expire_delta,
        before_create,
    )


async def guest_from_token(
    session: AsyncSession, token: Any, jwt_secret: str, jwt_algorithm: str
) -> Optional[User]:
    """The guest whose live session ``token`` is, or None."""
    from txwtf.core import authorized_session_verify, decode_jwt
    from txwtf.core.errors import TXWTFError

    if not isinstance(token, str) or not token:
        return None
    try:
        payload = decode_jwt(jwt_secret, jwt_algorithm, token)
        user = await authorized_session_verify(session, payload["uuid"], jwt_secret)
    except (TXWTFError, KeyError):
        return None
    if user is None or not user.is_guest:
        return None
    return user


# ---------------------------------------------------------------------------
# Merging into an account
# ---------------------------------------------------------------------------


def _one_to_one_of(user_id: int):
    return select(Conversation).where(
        Conversation.is_group == False,  # noqa: E712
        or_(
            Conversation.participant_1_id == user_id,
            Conversation.participant_2_id == user_id,
        ),
    )


async def _group_memberships(
    session: AsyncSession, user_id: int
) -> List[ConversationParticipant]:
    return (
        await session.exec(
            select(ConversationParticipant)
            .join(
                Conversation,
                Conversation.id == ConversationParticipant.conversation_id,
            )
            .where(
                Conversation.is_group == True,  # noqa: E712
                ConversationParticipant.user_id == user_id,
            )
        )
    ).all()


async def merge_summary(
    session: AsyncSession, guest: User, account_id: Optional[int] = None
) -> Dict[str, Any]:
    """The login response's ``guest_merge``: what a merge would move into
    ``account_id`` (a 1:1 with the account itself moves nowhere)."""
    one_to_one = [
        c
        for c in (await session.exec(_one_to_one_of(guest.id))).all()
        if account_id is None
        or account_id not in (c.participant_1_id, c.participant_2_id)
    ]
    groups = [
        p for p in await _group_memberships(session, guest.id) if p.left_at is None
    ]
    blocks = (
        await session.exec(select(UserBlock.id).where(UserBlock.blocker_id == guest.id))
    ).all()
    return {
        "guest": {"id": guest.id, "username": guest.username, "name": guest.name},
        "conversations": len(one_to_one) + len(groups),
        "blocks": len(blocks),
    }


async def verify_merge_proof(
    session: AsyncSession,
    guest: User,
    challenge: str,
    signature: str,
    store: Optional[GuestChallengeStore] = None,
) -> None:
    """A merge needs the guest's device to sign a fresh challenge, as at
    sign-in: a guest token alone, which may have leaked, isn't enough to make
    the guest part of an account for good. A hub's guest has no device key, so
    it can't be merged. Raises ``GuestLoginRefused``."""
    refused = GuestError(ErrorCode.GuestLoginRefused, "Guest proof refused")
    if not guest.guest_key or guest.guest_key.startswith(HUB_KEY_PREFIX):
        raise refused
    try:
        sig_bytes = b64url_decode(signature)
    except ValueError:
        raise refused
    store = store or get_challenge_store()
    if not await store.consume(challenge):
        raise refused
    message = signed_message(await instance_base_url(session), challenge)
    if not verify_signature(b64url_decode(guest.guest_key), sig_bytes, message):
        raise refused


async def _move_messages(
    session: AsyncSession,
    from_conversation: int,
    to_conversation: int,
    guest_id_: int,
    account_id: int,
) -> None:
    """Re-home a conversation's messages, the guest's sent as the account."""
    for model in (DirectMessage, EncryptedMessage):
        await session.exec(
            sa_update(model)
            .where(model.conversation_id == from_conversation)
            .where(model.sender_id == guest_id_)
            .values(sender_id=account_id, conversation_id=to_conversation)
        )
        await session.exec(
            sa_update(model)
            .where(model.conversation_id == from_conversation)
            .values(conversation_id=to_conversation)
        )


async def merge_guest(
    session: AsyncSession,
    guest: User,
    account: User,
    request: Optional[Any] = None,
) -> Dict[str, Any]:
    """Move a guest's conversations and blocks to ``account``, then remove it,
    all in one transaction: if any of it fails, nothing changes.

    - A 1:1 conversation with someone the account already has one with is
      folded into the account's; any other moves whole. One with the account
      itself is deleted with the guest (the account's files stay its own).
    - Group conversations move, the account taking the guest's place. An
      account that is in the group keeps its own place; one that left (or was
      removed) stays out.
    - The guest's blocks move, except one the account already has; and a
      block of the guest becomes a block of the account, so merging can't
      shed one.
    - Its call and DM rules (``CallPolicy``) move, unless the account has its
      own.

    The caller has checked the guest's device proof (:func:`verify_merge_proof`).
    """
    from txwtf.core import log_system_change
    from txwtf.core.events import emit_sessions_revoked

    if not guest.is_guest or account.is_guest or guest.id == account.id:
        raise GuestError(ErrorCode.InvalidInput, "Nothing to merge")
    moved = {"conversations": 0, "blocks": 0, "policy": False}
    guest_name, guest_id_ = guest.username, guest.id
    account_name, account_id = account.username, account.id

    try:
        for conv in (await session.exec(_one_to_one_of(guest_id_))).all():
            other = (
                conv.participant_2_id
                if conv.participant_1_id == guest_id_
                else conv.participant_1_id
            )
            if other == account_id or other is None:
                continue  # removed with the guest below
            p1, p2 = sorted([account_id, other])
            target = (
                await session.exec(
                    select(Conversation).where(
                        Conversation.is_group == False,  # noqa: E712
                        Conversation.participant_1_id == p1,
                        Conversation.participant_2_id == p2,
                    )
                )
            ).first()
            if target is not None:
                await _move_messages(session, conv.id, target.id, guest_id_, account_id)
                await session.exec(
                    sa_update(Call)
                    .where(Call.conversation_id == conv.id)
                    .values(conversation_id=target.id)
                )
                if conv.last_message_at is not None and (
                    target.last_message_at is None
                    or _aware(conv.last_message_at) > _aware(target.last_message_at)
                ):
                    target.last_message_at = conv.last_message_at
                    session.add(target)
                await session.exec(
                    sa_delete(ConversationParticipant).where(
                        ConversationParticipant.conversation_id == conv.id
                    )
                )
                await session.delete(conv)
            else:
                conv.participant_1_id, conv.participant_2_id = p1, p2
                if conv.creator_id == guest_id_:
                    conv.creator_id = account_id
                session.add(conv)
                await session.exec(
                    sa_update(ConversationParticipant)
                    .where(ConversationParticipant.conversation_id == conv.id)
                    .where(ConversationParticipant.user_id == guest_id_)
                    .values(user_id=account_id)
                )
                await _move_messages(session, conv.id, conv.id, guest_id_, account_id)
            moved["conversations"] += 1
        await session.flush()

        for part in await _group_memberships(session, guest_id_):
            mine = (
                await session.exec(
                    select(ConversationParticipant).where(
                        ConversationParticipant.conversation_id == part.conversation_id,
                        ConversationParticipant.user_id == account_id,
                    )
                )
            ).first()
            if mine is None:
                part.user_id = account_id
                session.add(part)
                if part.left_at is None:
                    moved["conversations"] += 1
            else:
                # In the group already, or left or removed from it: the
                # account's own standing wins; the guest's place goes.
                await session.delete(part)
            await _move_messages(
                session,
                part.conversation_id,
                part.conversation_id,
                guest_id_,
                account_id,
            )
        await session.flush()

        # Its calls: the account takes its place, unless it was in the call
        # too (then the guest's part goes with it below).
        await session.exec(
            sa_update(Call)
            .where(Call.creator_id == guest_id_)
            .values(creator_id=account_id)
        )
        in_calls = set(
            (
                await session.exec(
                    select(CallMember.call_id).where(CallMember.user_id == account_id)
                )
            ).all()
        )
        for part in (
            await session.exec(
                select(CallMember).where(CallMember.user_id == guest_id_)
            )
        ).all():
            if part.call_id not in in_calls:
                part.user_id = account_id
                session.add(part)

        # The guest's reactions follow its messages; a duplicate of one the
        # account already made goes with the guest below.
        mine = {
            (r.direct_message_id, r.emoji_id)
            for r in (
                await session.exec(
                    select(DMReaction).where(DMReaction.user_id == account_id)
                )
            ).all()
        }
        for reaction in (
            await session.exec(
                select(DMReaction).where(DMReaction.user_id == guest_id_)
            )
        ).all():
            if (reaction.direct_message_id, reaction.emoji_id) not in mine:
                reaction.user_id = account_id
                session.add(reaction)

        blocking = set(
            (
                await session.exec(
                    select(UserBlock.blocked_id).where(
                        UserBlock.blocker_id == account_id
                    )
                )
            ).all()
        )
        for block in (
            await session.exec(
                select(UserBlock).where(UserBlock.blocker_id == guest_id_)
            )
        ).all():
            if block.blocked_id == account_id or block.blocked_id in blocking:
                continue  # removed with the guest below
            block.blocker_id = account_id
            session.add(block)
            blocking.add(block.blocked_id)
            moved["blocks"] += 1
        blocked_by = set(
            (
                await session.exec(
                    select(UserBlock.blocker_id).where(
                        UserBlock.blocked_id == account_id
                    )
                )
            ).all()
        )
        for block in (
            await session.exec(
                select(UserBlock).where(UserBlock.blocked_id == guest_id_)
            )
        ).all():
            if block.blocker_id == account_id or block.blocker_id in blocked_by:
                continue  # removed with the guest below
            block.blocked_id = account_id
            session.add(block)
            blocked_by.add(block.blocker_id)

        # Its call and DM rules, unless the account has its own.
        from txwtf.core.model import CallPolicy

        if (
            await session.get(CallPolicy, guest_id_) is not None
            and await session.get(CallPolicy, account_id) is None
        ):
            await session.exec(
                sa_update(CallPolicy)
                .where(CallPolicy.user_id == guest_id_)
                .values(user_id=account_id)
            )
            moved["policy"] = True
        await session.flush()

        sessions = await _remove_guest_rows(session, guest)
        if sessions is None:
            raise GuestError(
                ErrorCode.InvalidInput,
                "This guest can't be merged; nothing was changed",
            )
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    session.expunge(guest)

    if sessions:
        await emit_sessions_revoked(sessions)
    await log_system_change(
        session,
        SystemLogEventCode.GuestRemoved,
        "removed guest {} [{}] (merged)".format(guest_name, guest_id_),
    )
    await log_system_change(
        session,
        SystemLogEventCode.GuestMerged,
        "merged guest {} into {} [{}]: {} conversation(s), {} block(s)".format(
            guest_name,
            account_name,
            account_id,
            moved["conversations"],
            moved["blocks"],
        ),
        request,
        None,
        account_id,
    )
    return moved


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Removal
# ---------------------------------------------------------------------------

# Nullable references to a user that are removed with it rather than set to
# NULL: a setting with no owner would read as a site-wide one.
_DELETE_EVEN_IF_NULLABLE = {("globalsettings", "user_id")}
# Nullable references that mean ownership: a guest holding one of these (it has
# no way to make them, but a transfer could) is kept rather than leave the row
# ownerless.
_KEEP_IF_OWNS = {
    ("bankaccount", "user_id"),
    ("currency", "user_id"),
    ("emailaddress", "owner_user_id"),
    ("emoji", "owner_user_id"),
    ("tag", "owner_user_id"),
}
# Tables other rows depend on that remove_guest clears itself (conversations
# and their messages) before the general pass.
_HANDLED_PARENTS = {"conversation", "directmessage", "encrypted_message", "call"}


def _references_to_user() -> List[Tuple[Any, Any]]:
    """Every ``(table, column)`` with a foreign key to ``user.id``."""
    refs = []
    for table in SQLModel.metadata.tables.values():
        for column in table.columns:
            for fk in column.foreign_keys:
                if fk.column.table.name == "user" and fk.column.name == "id":
                    refs.append((table, column))
    return refs


def _referenced_tables() -> set:
    """Names of tables some other table's foreign key points into."""
    names = set()
    for table in SQLModel.metadata.tables.values():
        for fk in table.foreign_keys:
            if fk.column.table is not table:
                names.add(fk.column.table.name)
    return names


async def _delete_messages(session: AsyncSession, dm_ids: List[int]) -> None:
    """Delete messages and what hangs off them, but not their files: those
    stay in their owners' storage."""
    if not dm_ids:
        return
    for model in (DMReaction, DMAttachment, DMUnlock):
        await session.exec(
            sa_delete(model).where(col(model.direct_message_id).in_(dm_ids))
        )
    await session.exec(
        sa_delete(DirectMessage).where(col(DirectMessage.id).in_(dm_ids))
    )


async def _delete_calls(session: AsyncSession, where) -> None:
    """Delete the calls matching ``where``, with their members."""
    ids = list((await session.exec(select(Call.id).where(where))).all())
    if not ids:
        return
    await session.exec(sa_delete(CallMember).where(col(CallMember.call_id).in_(ids)))
    await session.exec(sa_delete(Call).where(col(Call.id).in_(ids)))


async def _delete_one_to_one(
    session: AsyncSession, conv_id: int, guest_id_: int
) -> None:
    """Delete a guest's 1:1 conversation, with its calls. The guest's messages
    go with their files; the other side's messages go, but its files stay its
    own."""
    from txwtf.core.social import _hard_delete_dms

    await _delete_calls(session, Call.conversation_id == conv_id)

    rows = (
        await session.exec(
            select(DirectMessage.id, DirectMessage.sender_id).where(
                DirectMessage.conversation_id == conv_id
            )
        )
    ).all()
    guests_own = [i for i, sender in rows if sender == guest_id_]
    others = [i for i, sender in rows if sender != guest_id_]
    if guests_own:
        await session.exec(
            sa_delete(DMReaction).where(
                col(DMReaction.direct_message_id).in_(guests_own)
            )
        )
        await _hard_delete_dms(session, guests_own)
    await _delete_messages(session, others)
    await _delete_encrypted(
        session, EncryptedMessage.conversation_id == conv_id  # type: ignore[arg-type]
    )
    await session.exec(
        sa_delete(ConversationParticipant).where(
            ConversationParticipant.conversation_id == conv_id
        )
    )
    await session.exec(sa_delete(Conversation).where(Conversation.id == conv_id))


async def _delete_encrypted(session: AsyncSession, where) -> None:
    ids = list((await session.exec(select(EncryptedMessage.id).where(where))).all())
    if not ids:
        return
    await session.exec(
        sa_delete(EncryptedMessageKey).where(
            col(EncryptedMessageKey.encrypted_message_id).in_(ids)
        )
    )
    await session.exec(
        sa_delete(EncryptedMessage).where(col(EncryptedMessage.id).in_(ids))
    )


async def _leave_groups(session: AsyncSession, guest: User) -> None:
    """Take the guest out of its group conversations, deleting its messages."""
    from txwtf.core.social import _create_system_message, _hard_delete_dms

    for part in await _group_memberships(session, guest.id):
        conv_id = part.conversation_id
        dm_ids = list(
            (
                await session.exec(
                    select(DirectMessage.id).where(
                        DirectMessage.conversation_id == conv_id,
                        DirectMessage.sender_id == guest.id,
                    )
                )
            ).all()
        )
        if dm_ids:
            await session.exec(
                sa_delete(DMReaction).where(
                    col(DMReaction.direct_message_id).in_(dm_ids)
                )
            )
            await _hard_delete_dms(session, dm_ids)
        await _delete_encrypted(
            session,
            (EncryptedMessage.conversation_id == conv_id)
            & (EncryptedMessage.sender_id == guest.id),
        )
        if part.left_at is None:
            if part.role == "owner":
                # An owner can't leave others without one: hand it on to the
                # longest-standing admin, else member.
                heir = (
                    await session.exec(
                        select(ConversationParticipant)
                        .where(
                            ConversationParticipant.conversation_id == conv_id,
                            ConversationParticipant.user_id != guest.id,
                            ConversationParticipant.left_at == None,  # noqa: E711
                        )
                        .order_by(
                            (ConversationParticipant.role == "admin").desc(),
                            ConversationParticipant.id,
                        )
                    )
                ).first()
                if heir is not None:
                    heir.role = "owner"
                    session.add(heir)
            await _create_system_message(
                session, conv_id, "@{} left the group".format(guest.username)
            )
        await session.delete(part)
    await session.flush()


async def _remove_guest_rows(session: AsyncSession, guest: User) -> Optional[List[str]]:
    """Delete a guest and everything only its, without committing.

    Returns the uuids of its live sessions (to close once committed), or None
    when the guest must be kept: it owns a row other rows depend on (a post, a
    file, a group it created) or something with an owner (a bank account).
    A guest can't make those, and half-removing one would break them. On None
    the caller rolls back whatever this did.
    """
    user_id = guest.id
    # Hold the guest's row first: an insert naming it elsewhere (the request
    # log's writer, say) then waits for this transaction rather than landing
    # between clearing the references and deleting the row.
    await session.exec(select(User.id).where(User.id == user_id).with_for_update())
    parents = _referenced_tables()
    refs = _references_to_user()
    for table, column in refs:
        key = (table.name, column.name)
        if key in _KEEP_IF_OWNS:
            pass
        elif table.name == "user" or column.nullable:
            if key not in _DELETE_EVEN_IF_NULLABLE:
                continue
            if table.name not in parents:
                continue
        elif table.name not in parents or table.name in _HANDLED_PARENTS:
            continue
        owned = (
            await session.exec(select(column).where(column == user_id).limit(1))
        ).first()
        if owned is not None:
            logger.warning(
                "Keeping guest %s: it has %s rows it owns or others depend on",
                user_id,
                table.name,
            )
            return None

    sessions = list(
        (
            await session.exec(
                select(AuthorizedSession.uuid).where(
                    AuthorizedSession.user_id == user_id,
                    AuthorizedSession.active == True,  # noqa: E712
                )
            )
        ).all()
    )

    for conv in (await session.exec(_one_to_one_of(user_id))).all():
        await _delete_one_to_one(session, conv.id, user_id)
    await _leave_groups(session, guest)
    # Group calls it started (its part in others' calls goes below).
    await _delete_calls(session, Call.creator_id == user_id)
    for leftover in (
        select(Conversation.id).where(Conversation.creator_id == user_id),
        select(DirectMessage.id).where(DirectMessage.sender_id == user_id),
        select(EncryptedMessage.id).where(EncryptedMessage.sender_id == user_id),
    ):
        if (await session.exec(leftover.limit(1))).first() is not None:
            # A group it created (guests can't), or a message somewhere it
            # isn't a participant any more.
            logger.warning("Keeping guest %s: it created a conversation", user_id)
            return None
    await session.exec(
        sa_delete(UserBlock).where(
            or_(UserBlock.blocker_id == user_id, UserBlock.blocked_id == user_id)
        )
    )

    for table, column in refs:
        if table.name == "user" and column.name == "id":
            continue
        if column.nullable and (table.name, column.name) not in (
            _DELETE_EVEN_IF_NULLABLE
        ):
            await session.exec(
                sa_update(table).where(column == user_id).values({column.name: None})
            )
        elif table.name != "user":
            await session.exec(sa_delete(table).where(column == user_id))
    await session.exec(sa_delete(User).where(User.id == user_id))
    await session.flush()
    return sessions


async def remove_guest(
    session: AsyncSession, user_id: int, reason: str = "idle"
) -> bool:
    """Remove a guest row and everything that is only its, in one transaction.

    1:1 conversations are deleted: the guest's messages with its files, the
    other side's messages without theirs. The guest leaves its groups (handing
    on ownership) and its messages there are deleted; its blocks, either way,
    go; then every other row that names it is deleted, or has the reference
    set to NULL where the column allows it (the system log keeps its entries,
    unattributed). Its sessions are revoked. Returns False, changing nothing,
    for an account, or for a guest that must be kept (:func:`_remove_guest_rows`).
    """
    from txwtf.core import log_system_change
    from txwtf.core.events import emit_sessions_revoked

    guest = await session.get(User, user_id)
    if guest is None or not guest.is_guest:
        return False
    username = guest.username
    try:
        sessions = await _remove_guest_rows(session, guest)
        if sessions is None:
            await session.rollback()
            return False
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    session.expunge(guest)

    if sessions:
        await emit_sessions_revoked(sessions)
    await log_system_change(
        session,
        SystemLogEventCode.GuestRemoved,
        "removed guest {} [{}] ({})".format(username, user_id, reason),
    )
    return True


async def remove_idle_guests(
    session: AsyncSession, now: Optional[datetime] = None, limit: int = 500
) -> int:
    """Remove guests unused for ``guests.idle_days``. Returns how many. One
    guest that fails is logged and skipped; the rest still go."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=await idle_days(session))
    rows = (
        await session.exec(
            select(User.id)
            .where(User.is_guest == True)  # noqa: E712
            .where(
                or_(
                    User.guest_seen < cutoff,
                    (User.guest_seen == None)  # noqa: E711
                    & (User.created_time < cutoff),
                )
            )
            .order_by(User.id)
            .limit(limit)
        )
    ).all()
    removed = 0
    for user_id in rows:
        try:
            if await remove_guest(session, user_id, reason="idle"):
                removed += 1
        except Exception:
            logger.exception("Could not remove idle guest %s", user_id)
            try:
                await session.rollback()
            except Exception:
                pass
    return removed
