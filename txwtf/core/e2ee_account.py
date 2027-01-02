"""Account keys, signed device lists and device messages (multi-device E2EE).

Phase S2 of docs/roadmap/MULTI_DEVICE_E2EE.md. Built on the devices of S1
(:mod:`txwtf.core.e2ee_keys`):

- **The account key** (AK, Ed25519) signs the account's device list; the
  **account box key** (ABK, X25519) is the account's non-ratcheted sealing
  key. For an account with a legacy identity the first upload must use
  device 1's identity keys as AK and ABK, so the safety number and media
  grants carry over, unless the account resets.
- **The device list** is a JSON statement the client signs with the AK::

      {"v": 1, "user_id": 7, "version": 3,
       "account_box_x25519": "<b64>",
       "devices": [{"device_id": 1, "identity_key_ed25519": "<b64>",
                    "identity_key_x25519": "<b64>"}, ...],
       "revoked": [4, 5]}

  The signature is Ed25519 over ``DEVICE_LIST_CONTEXT`` followed by the
  statement's UTF-8 bytes exactly as sent; the server stores and serves those
  bytes unchanged. ``version`` only goes up. ``revoked`` is cumulative: it
  names every device of the account that is revoked once the list applies.
  Uploading a list makes the devices on it ``active`` and the devices in
  ``revoked`` ``revoked``; a pending device on neither stays pending.
- **Rotating the AK** (section 5.4) needs a rotation statement signed by both
  the old and the new AK (``ROTATION_CONTEXT``), unless the account resets.
- **Revoking** a device (a signed list without it, or ``DELETE`` without a
  signature) deletes its prekeys, pending device messages and undelivered
  message key rows; its bundle is no longer served and its key uploads are
  refused.
- **Device messages** are opaque blobs for one of the account's own devices
  (linking, section 5.2), deleted once fetched or after a day.

The server checks every signature it can so that a buggy client fails at
upload; clients check them again, and these checks add no security.
"""

import json
from datetime import timedelta
from typing import Any, Dict, List, Optional, Sequence, Union

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlalchemy import delete, or_, update
from sqlalchemy import func as _func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from txwtf.core.codes import ErrorCode
from txwtf.core.e2ee_keys import (
    LEGACY_DEVICE_ID,
    MAX_DEVICES,
    _decode_b64,
    _now,
    _resolve_user,
    _validate_key,
    _validate_sig,
    _wipe_prekeys,
    get_device,
    serialize_device,
)
from txwtf.core.errors import E2EEError
from txwtf.core.model import (
    E2EEDevice,
    E2EEDeviceMessage,
    EncryptedMessageKey,
    UserAccountKey,
    UserOneTimePreKey,
    UserSignedPreKey,
)

# Prefixes of the signed bytes, so an AK signature over one kind of statement
# (or over an SPK, when the AK is device 1's identity key) can't pass as
# another.
DEVICE_LIST_CONTEXT = b"txwtf-e2ee-device-list-v1:"
ROTATION_CONTEXT = b"txwtf-e2ee-account-key-rotation-v1:"

MAX_STATEMENT_LEN = 16 * 1024
MAX_ROTATIONS = 64
MAX_DEVICE_MESSAGE_LEN = 64 * 1024
MAX_PENDING_DEVICE_MESSAGES = 32
DEVICE_MESSAGE_TTL = timedelta(hours=24)


def _invalid(message: str) -> E2EEError:
    return E2EEError(ErrorCode.E2EEDeviceListInvalid, message)


def _verify(public_key: str, signature: str, context: bytes, statement: str, what):
    try:
        Ed25519PublicKey.from_public_bytes(_decode_b64(public_key)).verify(
            _decode_b64(signature), context + statement.encode("utf-8")
        )
    except InvalidSignature:
        raise _invalid(f"The {what} signature does not verify.")


def _load_statement(raw: Any, what: str) -> Dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        raise _invalid(f"{what} must be a JSON string.")
    if len(raw) > MAX_STATEMENT_LEN:
        raise _invalid(f"{what} is longer than {MAX_STATEMENT_LEN} characters.")
    try:
        statement = json.loads(raw)
    except ValueError:
        raise _invalid(f"{what} is not valid JSON.")
    if not isinstance(statement, dict) or statement.get("v") != 1:
        raise _invalid(f"{what} must be an object with v: 1.")
    return statement


def _int(value: Any, what: str, *, minimum: int) -> int:
    # bool is an int in Python; a statement saying true isn't a number.
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise _invalid(f"{what} must be an integer of at least {minimum}.")
    return value


def parse_device_list(
    raw: Any, signature: Any, *, account_key_ed25519: str, user_id: int
) -> Dict[str, Any]:
    """Check a signed device list's form and signature; return it parsed.

    Returns ``{"version", "account_box_x25519", "devices": {id: (ed, x)},
    "revoked": set}``. Whether it fits the account's devices is checked by
    :func:`_apply_device_list`.
    """
    statement = _load_statement(raw, "device_list")
    signature = _validate_sig(signature, field="device_list_signature")
    _verify(account_key_ed25519, signature, DEVICE_LIST_CONTEXT, raw, "device list")

    if statement.get("user_id") != user_id:
        raise _invalid("The device list is for another account.")
    version = _int(statement.get("version"), "version", minimum=1)
    abk = _validate_key(
        statement.get("account_box_x25519"), field="device_list.account_box_x25519"
    )

    entries = statement.get("devices")
    if not isinstance(entries, list) or not entries:
        raise _invalid("devices must be a non-empty list.")
    if len(entries) > MAX_DEVICES:
        raise _invalid(f"A list can name at most {MAX_DEVICES} devices.")
    devices: Dict[int, tuple] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise _invalid("Each device must be an object.")
        device_id = _int(entry.get("device_id"), "device_id", minimum=1)
        if device_id in devices:
            raise _invalid(f"Device {device_id} is listed twice.")
        devices[device_id] = (
            _validate_key(
                entry.get("identity_key_ed25519"), field="identity_key_ed25519"
            ),
            _validate_key(
                entry.get("identity_key_x25519"), field="identity_key_x25519"
            ),
        )

    revoked_raw = statement.get("revoked", [])
    if not isinstance(revoked_raw, list):
        raise _invalid("revoked must be a list of device ids.")
    revoked = {_int(r, "revoked device_id", minimum=1) for r in revoked_raw}
    both = revoked & set(devices)
    if both:
        raise _invalid(f"Devices {sorted(both)} are both listed and revoked.")

    return {
        "version": version,
        "account_box_x25519": abk,
        "devices": devices,
        "revoked": revoked,
    }


async def get_account_row(
    session: AsyncSession, user_id: int
) -> Optional[UserAccountKey]:
    return (
        await session.exec(
            select(UserAccountKey).where(UserAccountKey.user_id == user_id)
        )
    ).first()


def _serialize_account(row: UserAccountKey) -> Dict[str, Any]:
    try:
        rotations = json.loads(row.rotations or "[]")
    except ValueError:
        rotations = []
    return {
        "user_id": row.user_id,
        "account_key_ed25519": row.account_key_ed25519,
        "account_box_x25519": row.account_box_x25519,
        "device_list": row.device_list,
        "device_list_signature": row.device_list_signature,
        "device_list_version": row.device_list_version,
        "rotations": rotations,
    }


async def get_account(session: AsyncSession, user: Union[int, str]) -> Dict[str, Any]:
    """A user's AK, ABK, signed device list and rotations (all public)."""
    row = await _resolve_user(session, user)
    account = await get_account_row(session, row.id)
    if account is None:
        raise E2EEError(
            ErrorCode.E2EEAccountNotFound, "This account has no account key yet."
        )
    return dict(_serialize_account(account), username=row.username)


async def revoke_device(session: AsyncSession, device: E2EEDevice) -> None:
    """Revoke a device: no bundle, no key uploads, no pending messages.

    Its message key rows that were never delivered go too (section 5.3);
    only that device could open them. A null ``recipient_device_id`` is
    device 1's.
    """
    device.status = "revoked"
    device.revoked_at = _now()
    session.add(device)
    await _wipe_prekeys(session, device.user_id, device.device_id)
    await session.exec(
        delete(E2EEDeviceMessage)
        .where(
            E2EEDeviceMessage.user_id == device.user_id,
            E2EEDeviceMessage.device_id == device.device_id,
        )
        .execution_options(synchronize_session=False)
    )
    for_device = EncryptedMessageKey.recipient_device_id == device.device_id
    if device.device_id == LEGACY_DEVICE_ID:
        for_device = or_(for_device, EncryptedMessageKey.recipient_device_id.is_(None))
    await session.exec(
        delete(EncryptedMessageKey)
        .where(
            EncryptedMessageKey.recipient_id == device.user_id,
            for_device,
            EncryptedMessageKey.delivered_at.is_(None),
        )
        .execution_options(synchronize_session=False)
    )


async def _apply_device_list(
    session: AsyncSession, user_id: int, parsed: Dict[str, Any], *, reset: bool
) -> None:
    """Check a parsed list against the account's devices, then apply it."""
    devices = {
        d.device_id: d
        for d in (
            await session.exec(select(E2EEDevice).where(E2EEDevice.user_id == user_id))
        ).all()
    }
    listed = parsed["devices"]
    revoked = parsed["revoked"]

    for device_id, (ed, x) in listed.items():
        device = devices.get(device_id)
        if device is None:
            raise _invalid(f"This account has no device {device_id}.")
        if device.status == "revoked":
            raise _invalid(f"Device {device_id} is revoked and can't come back.")
        if (device.identity_key_ed25519, device.identity_key_x25519) != (ed, x):
            raise _invalid(
                f"Device {device_id}'s keys on the list aren't its registered keys."
            )
        if reset and device.status != "pending":
            raise _invalid(
                "A reset can only list new (pending) devices; every older "
                f"device is revoked, device {device_id} included."
            )
    unknown = revoked - set(devices)
    if unknown:
        raise _invalid(f"This account has no devices {sorted(unknown)}.")

    must_revoke = {i for i, d in devices.items() if d.status == "revoked"}
    for device_id, device in devices.items():
        if device_id in listed:
            continue
        if reset or device.status in ("active", "inactive"):
            must_revoke.add(device_id)
    missing = must_revoke - revoked
    if missing:
        raise _invalid(
            f"revoked must name devices {sorted(missing)}: a device that is "
            "revoked, or taken off the list, stays in revoked."
        )

    for device_id in listed:
        device = devices[device_id]
        if device.status != "active":
            device.status = "active"
            session.add(device)
    for device_id in revoked:
        device = devices[device_id]
        if device.status != "revoked":
            await revoke_device(session, device)


def _check_rotation(
    rotation: Any,
    *,
    user_id: int,
    old_key: str,
    new_key: str,
    new_box_key: str,
    version: int,
) -> Dict[str, str]:
    """Check a rotation statement signed by both the old and the new AK::

        {"v": 1, "user_id": 7, "from": "<old AK>", "to": "<new AK>",
         "account_box_x25519": "<new ABK>", "device_list_version": 4}

    sent as ``{"statement": "<that JSON>", "old_signature": "<b64>",
    "new_signature": "<b64>"}``.
    """
    if not isinstance(rotation, dict):
        raise E2EEError(
            ErrorCode.E2EEIdentityMismatch,
            "A new account key needs a rotation statement signed by the old "
            "and the new key, or reset: true.",
        )
    raw = rotation.get("statement")
    statement = _load_statement(raw, "rotation.statement")
    old_sig = _validate_sig(rotation.get("old_signature"), field="old_signature")
    new_sig = _validate_sig(rotation.get("new_signature"), field="new_signature")
    expected = {
        "user_id": user_id,
        "from": old_key,
        "to": new_key,
        "account_box_x25519": new_box_key,
        "device_list_version": version,
    }
    for field, value in expected.items():
        if statement.get(field) != value:
            raise _invalid(f"rotation.statement {field} doesn't match the upload.")
    _verify(old_key, old_sig, ROTATION_CONTEXT, raw, "rotation's old-key")
    _verify(new_key, new_sig, ROTATION_CONTEXT, raw, "rotation's new-key")
    return {"statement": raw, "old_signature": old_sig, "new_signature": new_sig}


def _stale(version: int) -> E2EEError:
    return E2EEError(
        ErrorCode.E2EEDeviceListStale,
        f"The device list's version must be higher than {version}.",
    )


async def put_account(
    session: AsyncSession,
    user_id: int,
    *,
    account_key_ed25519: str,
    account_box_x25519: str,
    device_list: str,
    device_list_signature: str,
    reset: bool = False,
    rotation: Optional[Dict[str, Any]] = None,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Set the account's AK and ABK with a signed device list.

    - First upload: if device 1 (the legacy identity) exists, AK and ABK must
      be its identity keys (section 2), unless ``reset``.
    - Same AK again: a list update that may also change the ABK.
    - A different AK: needs a ``rotation`` statement (section 5.4), unless
      ``reset``.
    - ``reset`` (section 8.3): any new AK; the list may name only pending
      devices, and every other device is revoked. Earlier rotations are
      dropped.

    The list's version must be higher than the stored one, reset or not.
    """
    ak = _validate_key(account_key_ed25519, field="account_key_ed25519")
    abk = _validate_key(account_box_x25519, field="account_box_x25519")
    parsed = parse_device_list(
        device_list,
        device_list_signature,
        account_key_ed25519=ak,
        user_id=user_id,
    )
    if parsed["account_box_x25519"] != abk:
        raise _invalid("The device list's account_box_x25519 isn't the ABK sent.")

    existing = await get_account_row(session, user_id)
    rotations: List[Dict[str, str]] = []
    if existing is not None:
        if parsed["version"] <= existing.device_list_version:
            raise _stale(existing.device_list_version)
        try:
            rotations = json.loads(existing.rotations or "[]")
        except ValueError:
            rotations = []

    if reset:
        rotations = []
    elif existing is None:
        legacy = await get_device(session, user_id, LEGACY_DEVICE_ID)
        if legacy is not None and legacy.status != "revoked":
            if (legacy.identity_key_ed25519, legacy.identity_key_x25519) != (ak, abk):
                raise E2EEError(
                    ErrorCode.E2EEIdentityMismatch,
                    "The first account key and box key must be device 1's "
                    "identity keys, unless reset: true.",
                )
    elif ak != existing.account_key_ed25519:
        rotations.append(
            _check_rotation(
                rotation,
                user_id=user_id,
                old_key=existing.account_key_ed25519,
                new_key=ak,
                new_box_key=abk,
                version=parsed["version"],
            )
        )
        if len(rotations) > MAX_ROTATIONS:
            raise _invalid(f"An account keeps at most {MAX_ROTATIONS} rotations.")

    await _apply_device_list(session, user_id, parsed, reset=reset)

    values = dict(
        account_key_ed25519=ak,
        account_box_x25519=abk,
        device_list=device_list,
        device_list_signature=device_list_signature,
        device_list_version=parsed["version"],
        rotations=json.dumps(rotations),
        updated_at=_now(),
    )
    await _store(session, user_id, existing, values)
    if do_commit:
        await session.commit()
    return _serialize_account(await get_account_row(session, user_id))


async def put_device_list(
    session: AsyncSession,
    user_id: int,
    *,
    device_list: str,
    device_list_signature: str,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Upload a new device list signed by the account's current AK.

    The ABK can't change here (use :func:`put_account`).
    """
    existing = await get_account_row(session, user_id)
    if existing is None:
        raise E2EEError(
            ErrorCode.E2EEAccountNotFound,
            "Set the account key first (PUT /e2ee/account).",
        )
    parsed = parse_device_list(
        device_list,
        device_list_signature,
        account_key_ed25519=existing.account_key_ed25519,
        user_id=user_id,
    )
    if parsed["account_box_x25519"] != existing.account_box_x25519:
        raise _invalid(
            "The device list's account_box_x25519 isn't the account's; "
            "change the box key with PUT /e2ee/account."
        )
    if parsed["version"] <= existing.device_list_version:
        raise _stale(existing.device_list_version)

    await _apply_device_list(session, user_id, parsed, reset=False)
    await _store(
        session,
        user_id,
        existing,
        dict(
            device_list=device_list,
            device_list_signature=device_list_signature,
            device_list_version=parsed["version"],
            updated_at=_now(),
        ),
    )
    if do_commit:
        await session.commit()
    return _serialize_account(await get_account_row(session, user_id))


async def _store(
    session: AsyncSession,
    user_id: int,
    existing: Optional[UserAccountKey],
    values: Dict[str, Any],
) -> None:
    """Write the account row; of two racing uploads, only one lands."""
    if existing is None:
        session.add(UserAccountKey(user_id=user_id, **values))
        try:
            await session.flush()
        except IntegrityError:
            await session.rollback()
            raise _stale(0)
        return
    old_version = existing.device_list_version
    result = await session.exec(
        update(UserAccountKey)
        .where(
            UserAccountKey.user_id == user_id,
            UserAccountKey.device_list_version == old_version,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await session.rollback()
        raise _stale(old_version)
    await session.refresh(existing)


async def revoke_device_unsigned(
    session: AsyncSession, user_id: int, device_id: int, *, do_commit: bool = True
) -> E2EEDevice:
    """``DELETE /e2ee/devices/{id}``: revoke without the AK (section 5.3).

    The device's signed list still names it until a new list says otherwise;
    the server stops serving it at once.
    """
    device = await get_device(session, user_id, device_id)
    if device is None or device.status == "revoked":
        raise E2EEError(ErrorCode.E2EEDeviceNotFound, "No such device.")
    await revoke_device(session, device)
    if do_commit:
        await session.commit()
        await session.refresh(device)
    return device


def parse_device_ids(value: Optional[str]) -> Optional[List[int]]:
    """``device_ids=2,5`` → ``[2, 5]``; None when absent."""
    if value is None:
        return None
    ids = []
    for part in value.split(","):
        part = part.strip()
        if not part.isdigit():
            raise E2EEError(
                ErrorCode.InvalidInput,
                "device_ids must be comma-separated device ids.",
            )
        ids.append(int(part))
    return ids


async def get_device_bundles(
    session: AsyncSession,
    user: Union[int, str],
    *,
    device_ids: Optional[Sequence[int]] = None,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """``GET /e2ee/keys/{user}?devices=all``: every active device's bundle.

    Consumes one OPK per device returned. ``device_ids`` limits it to those
    devices. Devices that aren't active, or have no active SPK, are left
    out. ``account`` is the AK, ABK and signed list, or None for an account
    that never uploaded one (then only device 1 can be active).
    """
    row = await _resolve_user(session, user)
    stmt = (
        select(E2EEDevice)
        .where(E2EEDevice.user_id == row.id, E2EEDevice.status == "active")
        .order_by(E2EEDevice.device_id)
    )
    if device_ids is not None:
        stmt = stmt.where(E2EEDevice.device_id.in_(list(device_ids)))
    bundles = []
    for device in (await session.exec(stmt)).all():
        spk = (
            await session.exec(
                select(UserSignedPreKey).where(
                    UserSignedPreKey.user_id == row.id,
                    UserSignedPreKey.device_id == device.device_id,
                    UserSignedPreKey.active == True,  # noqa: E712
                )
            )
        ).first()
        if spk is None:
            continue
        opk = (
            await session.exec(
                select(UserOneTimePreKey)
                .where(
                    UserOneTimePreKey.user_id == row.id,
                    UserOneTimePreKey.device_id == device.device_id,
                    UserOneTimePreKey.consumed == False,  # noqa: E712
                )
                .order_by(UserOneTimePreKey.key_id)
                .limit(1)
            )
        ).first()
        one_time_prekey = None
        if opk is not None:
            opk.consumed = True
            opk.consumed_at = _now()
            session.add(opk)
            one_time_prekey = {"key_id": opk.key_id, "public_key": opk.public_key}
        bundles.append(
            {
                "device_id": device.device_id,
                "registration_id": device.registration_id,
                "identity_key_ed25519": device.identity_key_ed25519,
                "identity_key_x25519": device.identity_key_x25519,
                "protocols": [p for p in device.protocols.split(",") if p],
                "signed_prekey": {
                    "key_id": spk.key_id,
                    "public_key": spk.public_key,
                    "signature": spk.signature,
                },
                "one_time_prekey": one_time_prekey,
            }
        )
    account = await get_account_row(session, row.id)
    if do_commit:
        await session.commit()
    return {
        "user_id": row.id,
        "username": row.username,
        "account": _serialize_account(account) if account is not None else None,
        "devices": bundles,
    }


async def _live_device(
    session: AsyncSession, user_id: int, device_id: int
) -> E2EEDevice:
    device = await get_device(session, user_id, device_id)
    if device is None or device.status == "revoked":
        raise E2EEError(ErrorCode.E2EEDeviceNotFound, "No such device.")
    return device


async def _prune_device_messages(session: AsyncSession) -> None:
    await session.exec(
        delete(E2EEDeviceMessage)
        .where(E2EEDeviceMessage.created_at < _now() - DEVICE_MESSAGE_TTL)
        .execution_options(synchronize_session=False)
    )


async def leave_device_message(
    session: AsyncSession,
    user_id: int,
    device_id: int,
    *,
    body: Any,
    from_device_id: Optional[int] = None,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Leave an opaque blob for one of the caller's own devices."""
    if not isinstance(body, str) or not body:
        raise E2EEError(ErrorCode.InvalidInput, "body must be a non-empty string.")
    if len(body) > MAX_DEVICE_MESSAGE_LEN:
        raise E2EEError(
            ErrorCode.InvalidInput,
            f"body must be at most {MAX_DEVICE_MESSAGE_LEN} characters.",
        )
    await _live_device(session, user_id, device_id)
    if from_device_id is not None:
        if not isinstance(from_device_id, int) or isinstance(from_device_id, bool):
            raise E2EEError(ErrorCode.InvalidInput, "from_device_id must be an int.")
        await _live_device(session, user_id, from_device_id)

    await _prune_device_messages(session)
    pending = (
        await session.exec(
            select(_func.count())
            .select_from(E2EEDeviceMessage)
            .where(
                E2EEDeviceMessage.user_id == user_id,
                E2EEDeviceMessage.device_id == device_id,
            )
        )
    ).one()
    if int(pending) >= MAX_PENDING_DEVICE_MESSAGES:
        raise E2EEError(
            ErrorCode.E2EEDeviceMessageLimitExceeded,
            f"Device {device_id} already has {MAX_PENDING_DEVICE_MESSAGES} "
            "messages waiting.",
        )
    message = E2EEDeviceMessage(
        user_id=user_id,
        device_id=device_id,
        sender_device_id=from_device_id,
        body=body,
        created_at=_now(),
    )
    session.add(message)
    if do_commit:
        await session.commit()
        await session.refresh(message)
    return {"id": message.id, "device_id": device_id}


async def take_device_messages(
    session: AsyncSession, user_id: int, device_id: int
) -> List[Dict[str, Any]]:
    """Return and delete the blobs waiting for one of the caller's devices.

    Each blob is returned once: of two racing fetches, the one whose delete
    removed the row returns it.
    """
    await _live_device(session, user_id, device_id)
    rows = (
        await session.exec(
            select(E2EEDeviceMessage)
            .where(
                E2EEDeviceMessage.user_id == user_id,
                E2EEDeviceMessage.device_id == device_id,
                E2EEDeviceMessage.created_at >= _now() - DEVICE_MESSAGE_TTL,
            )
            .order_by(E2EEDeviceMessage.id)
        )
    ).all()
    taken = [
        {
            "id": r.id,
            "from_device_id": r.sender_device_id,
            "body": r.body,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
    out = []
    for item in taken:
        result = await session.exec(
            delete(E2EEDeviceMessage)
            .where(E2EEDeviceMessage.id == item["id"])
            .execution_options(synchronize_session=False)
        )
        if result.rowcount == 1:
            out.append(item)
    await _prune_device_messages(session)
    await session.commit()
    return out
