import asyncio
import cProfile
from collections import defaultdict
import hmac
import logging
from hashlib import sha256
import pstats
import random
import re
import secrets
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import time
from typing import (
    Tuple,
    Any,
    Iterable,
    List,
    Optional,
    Dict,
    Sequence,
    Set,
    Union,
    Type,
)
import uuid

import anyio
import jwt
from jwt.exceptions import InvalidSignatureError

from pydantic import EmailStr

from sqlmodel import select, col, or_
from sqlmodel.ext.asyncio.session import AsyncSession

from sqlalchemy.exc import NoResultFound, IntegrityError
from sqlalchemy import func, inspect

from email_validator import validate_email, EmailNotValidError

from asyncer import asyncify

from werkzeug.security import generate_password_hash, check_password_hash

from txwtf.core.model import (
    AuthorizedSession,
    GlobalSettings,
    Group,
    GroupAssociation,
    User,
    SystemLog,
    GroupPermission,
    ObjectMetadata,
    SystemObject,
    UserStatus,
    UserPreference,
    UserFile,
)
from txwtf.core.codes import (
    SystemLogEventCode,
    ErrorCode,
    PermissionCode,
    PermissionGroups,
)
from txwtf.core.defaults import (
    SITE_LOGO,
    SITE_LOGO_SMALL,
    AVATAR,
    CARD_IMAGE,
    HEADER_IMAGE,
    PASSWORD_SPECIAL_SYMBOLS,
    PASSWORD_MINIMUM_LENGTH,
    PASSWORD_MAXIMUM_LENGTH,
    PASSWORD_SPECIAL_SYMBOLS_ENABLED,
    PASSWORD_MINIMUM_LENGTH_ENABLED,
    PASSWORD_MAXIMUM_LENGTH_ENABLED,
    PASSWORD_DIGIT_ENABLED,
    PASSWORD_UPPER_ENABLED,
    PASSWORD_LOWER_ENABLED,
    EMAIL_VALIDATE_DELIVERABILITY_ENABLED,
    DEFAULT_USER_GROUP,
    DEFAULT_USER_GROUP_DESCRIPTION,
    DEFAULT_ADMIN_GROUP,
    DEFAULT_ADMIN_GROUP_DESCRIPTION,
    SYSTEM_TIMEZONE,
    BACKGROUND_MODE,
    BACKGROUND_WEBGL_TYPE,
    BACKGROUND_ATTACHMENT_FIT,
    BACKGROUND_VIDEOS_FIT,
    BACKGROUND_VIDEOS_CYCLE,
    VALID_BACKGROUND_MODES,
    VALID_BACKGROUND_WEBGL_TYPES,
    VALID_BACKGROUND_ATTACHMENT_FITS,
    USER_AWAY_TIMEOUT_MINUTES,
    USER_STATUS_CHECK_INTERVAL_SECONDS,
    ACTIVITY_EXCLUDED_ENDPOINTS,
)
from txwtf.core.errors import (
    AuthorizedSessionError,
    PasswordError,
    RegistrationError,
    LoginError,
    LogoutError,
    SettingsError,
    UserError,
    GroupError,
    PermissionError,
    TXWTFError,
    DatabaseError,
)
from txwtf.core import country_policy
from txwtf.core.events import (
    get_event_bus,
    emit_user_event,
    emit_admin_event,
    emit_sessions_revoked,
    EventType,
)

logger = logging.getLogger(__name__)
LOG_FORMAT = "%(asctime)s %(levelname)-8.8s [%(name)s:%(lineno)s] %(message)s"


def setup_logging(log="-", log_level=logging.INFO, log_format=LOG_FORMAT):
    """
    Initialize logging for the app.
    """
    root = logging.getLogger()
    formatter = logging.Formatter(log_format)

    if log == "-":
        sh = logging.StreamHandler()
        sh.setLevel(log_level)
        sh.setFormatter(formatter)
        root.addHandler(sh)
    elif log:
        fh = logging.FileHandler(filename=log, mode="w")
        fh.setLevel(log_level)
        fh.setFormatter(formatter)
        root.addHandler(fh)

    root.setLevel(log_level)


def hash(val: str) -> str:
    return sha256(val.encode()).hexdigest()


def gen_secret() -> str:
    return hash(str(secrets.SystemRandom().getrandbits(128)))


# Set by the API factory (create_app) from the JWT secret it runs with; see
# set_code_hmac_key. Takes precedence over the environment.
_CODE_HMAC_KEY: Optional[str] = None

# Wrong guesses allowed against a user's pending email-verification code
# before it is burned. Matches EmailVerification.max_attempts.
EMAIL_VERIFY_MAX_ATTEMPTS = 5


def set_code_hmac_key(secret: Optional[str]) -> None:
    """Key verification-code hashes from the server's JWT secret.

    The key is derived from ``secret`` rather than being the secret itself, so
    the two uses stay separate. ``None`` or ``""`` clears it, and
    :func:`_code_hmac_key` falls back to the environment.
    """
    global _CODE_HMAC_KEY
    _CODE_HMAC_KEY = _derive_code_hmac_key(secret) if secret else None


def _derive_code_hmac_key(secret: str) -> str:
    return hmac.new(secret.encode(), b"txwtf verification codes", sha256).hexdigest()


def _code_hmac_key() -> str:
    """Return a stable server-side secret used to key verification-code hashes.

    A keyed hash means a database leak alone cannot brute-force low-entropy
    (6-digit) verification/reset codes offline. The key is the one
    :func:`set_code_hmac_key` installed (create_app does so with its JWT
    secret, however that secret was supplied), else one derived from
    ``TXWTF_API_JWT_SECRET`` or ``TXWTF_JWT_SECRET``. With none of these it
    returns ``""`` and :func:`_hash_verification_code` degrades to a
    per-record salted SHA-256 (which still defeats rainbow tables and removes
    plaintext-at-rest). We intentionally do NOT fall back to a random
    per-process default, since that would make stored hashes unverifiable
    across workers/restarts.
    """
    if _CODE_HMAC_KEY:
        return _CODE_HMAC_KEY
    try:
        from decouple import config

        secret = config("TXWTF_API_JWT_SECRET", default="") or config(
            "TXWTF_JWT_SECRET", default=""
        )
    except Exception:  # pragma: no cover - defensive
        return ""
    return _derive_code_hmac_key(secret) if secret else ""


def _hash_verification_code(
    code: str,
    salt: Optional[str] = None,
    *,
    salt_bytes: int = 16,
    digest_len: int = 64,
) -> str:
    """Hash a verification/reset code as ``"<salt>$<digest>"``.

    Uses HMAC-SHA256 keyed by (server secret + per-record salt). This lets us
    store only a keyed, salted hash of a code instead of the plaintext. The
    ``salt_bytes``/``digest_len`` knobs let the result fit narrower columns
    (e.g. the legacy 32-char ``User.email_verification_code``). Verify with
    :func:`_verify_verification_code` (constant time).
    """
    if salt is None:
        salt = secrets.token_hex(salt_bytes)
    key = (_code_hmac_key() + salt).encode()
    digest = hmac.new(key, (code or "").encode(), sha256).hexdigest()[:digest_len]
    return "{}${}".format(salt, digest)


def _verify_verification_code(code: str, stored: Optional[str]) -> bool:
    """Constant-time compare of ``code`` against a stored ``"<salt>$<digest>"``.

    Reconstructs the salt/digest widths from ``stored`` so it validates hashes
    written at any width. Returns False for empty/malformed stored values.
    """
    if not stored or "$" not in stored:
        return False
    salt, _, digest = stored.partition("$")
    if not salt or not digest:
        return False
    expected = _hash_verification_code(
        code, salt=salt, salt_bytes=len(salt) // 2, digest_len=len(digest)
    )
    return hmac.compare_digest(expected, stored)


# Minimum wall-clock time (seconds) that a password-reset request handler
# must take, so that "email exists/verified" (which does a synchronous SMTP
# send) is not measurably slower than "no such email" and the two cannot be
# distinguished by timing (account enumeration).
#
# TODO(security): a fixed floor only masks enumeration when the real SMTP send
# stays under the floor; a slow/timing-out mail server can still exceed 0.5s and
# leak the "email exists" branch. Fully equalizing this needs to move the email
# dispatch off the request path (async/queued send so the handler returns in
# constant time regardless of delivery). Requires architectural work; tracked
# separately.
_RESET_RESPONSE_FLOOR_SECONDS = 0.5


async def _uniform_response_delay(
    start_monotonic: float, floor_seconds: float = _RESET_RESPONSE_FLOOR_SECONDS
) -> None:
    """Sleep so the elapsed time since ``start_monotonic`` reaches a floor.

    Used to make valid vs. invalid password-reset responses take a uniform
    amount of time regardless of whether an email was actually dispatched.
    """
    remaining = floor_seconds - (time.monotonic() - start_monotonic)
    if remaining > 0:
        await asyncio.sleep(remaining)


def gen_pw(length=16) -> str:
    """
    Generate a random password that passes the password checks.
    """
    base_pw = list(secrets.token_urlsafe(length - 4))
    base_pw.insert(random.randint(0, len(base_pw) - 1), random.choice("$@#%"))
    base_pw.insert(random.randint(0, len(base_pw) - 1), str(random.randint(0, 9)))
    lower_list = [chr(i) for i in range(97, 123)]
    base_pw.insert(random.randint(0, len(base_pw) - 1), random.choice(lower_list))
    upper_list = [chr(i) for i in range(65, 91)]
    base_pw.insert(random.randint(0, len(base_pw) - 1), random.choice(upper_list))
    return "".join(base_pw)


def gen_user() -> User:
    """
    Generate a random user record with guaranteed-unique username and email.

    Faker's data pool is finite, so we append a short UUID suffix to
    both username and email to avoid collisions when many users are
    generated against the same database (e.g. across test runs).

    The username is truncated so the total (base + '_' + 8-hex suffix)
    never exceeds the 31-character valid_identifier limit.

    Needs the optional ``faker`` package (the ``sim`` extra, or the dev
    group); it is imported here so the server itself does not depend on it.
    """
    try:
        from faker import Faker
    except ImportError as exc:
        raise ImportError(
            "gen_user() needs the 'faker' package. Install it with "
            "pip install 'txwtf[sim]' (or poetry install --extras sim)."
        ) from exc

    fake = Faker()
    profile = fake.simple_profile()
    suffix = uuid.uuid4().hex[:8]
    # valid_identifier allows max 31 chars; reserve 9 for "_" + 8-hex suffix
    base_username = profile["username"][:22]
    username = f"{base_username}_{suffix}"
    # Build a unique email by inserting the suffix before the @ sign
    local, domain = profile["mail"].rsplit("@", 1)
    email = f"{local}_{suffix}@{domain}"
    ud = {
        "username": username,
        "password": gen_pw(),
        "name": profile["name"],
        "email": email,
    }
    return User(**ud)


async def create_system_object(
    session: AsyncSession, obj_type: Type[SystemObject], **kwargs
) -> SystemObject:
    """
    Create a new system object with its associated metadata record.

    Uses flush() for intermediate steps to get IDs without closing the transaction,
    then a single commit() at the end to persist everything atomically.
    """
    try:
        metadata = ObjectMetadata(created_by=get_session_user(session))
        session.add(metadata)
        await session.flush()  # get metadata id before creating object

        new_obj = obj_type(**kwargs)
        new_obj.metadata_id = metadata.id
        session.add(new_obj)
        await session.commit()  # single commit for the entire operation

        return new_obj
    except IntegrityError as e:
        await session.rollback()
        raise DatabaseError(ErrorCode.DatabaseIntegrityError, str(e))


def remote_addr(request):
    """
    The client's address, resolved the way the rate limiter, the request log
    and the country policy resolve it
    (:func:`txwtf.core.ratelimit.client_identity`).

    ``X-Forwarded-For`` is believed only when the immediate peer is a trusted
    proxy (``TXWTF_TRUSTED_PROXIES``, default loopback and private ranges); the
    chain is then walked right-to-left to the first address that is not a
    trusted proxy. From any other peer the header is ignored and the socket
    address is used. Returns None when there is no address at all.
    """
    from txwtf.core.ratelimit import client_identity

    peer = getattr(request, "remote_addr", None)
    if peer is None:
        client = getattr(request, "client", None)
        peer = getattr(client, "host", None)
    headers = getattr(request, "headers", None) or {}
    addr = client_identity(peer, headers.get("X-Forwarded-For"))
    return None if addr == "unknown" else addr


def request_compat(request, user_agent):
    """
    Add fields to request to make the object compatible with txwtf routines
    that read request data and expect the attributes provided by flask.
    """
    request.remote_addr = request.client.host
    request.endpoint = str(request.url)
    request.user_agent = user_agent
    request.referrer = request.headers.get("referer")
    return request


@contextmanager
def cli_context(obj):
    """
    Context manager for CLI options.
    """
    if obj.profiling:
        logger.info("enabling profiling")
        pr = cProfile.Profile()
        pr.enable()

    yield obj

    if obj.profiling:
        pr.disable()
        prof = pstats.Stats(pr, stream=sys.stdout)
        ps = prof.sort_stats("cumulative")
        ps.print_stats(300)


def stub():
    return True


def valid_identifier(value):
    """
    Return whether the value is a valid identifier string for
    usernames, hashtags, settings names and other objects in the system.

    Valid identifiers:
    - Start with underscore or letter
    - Contain letters, digits, underscores, or hyphens
    - 1-31 characters total
    """
    # Extended identifier regex (allows hyphens for settings names)
    ident_re = r"^[_a-zA-Z][_a-zA-Z0-9-]{0,30}$"
    return re.match(ident_re, value) is not None


# Settings that hold a SECRET (private keys or credentials). Only these
# unowned/system settings are restricted to the top-tier SettingRead/Has/List
# -- restricting ALL unowned settings broke legitimate readers (e.g. federated
# search reading non-secret federation config).
#
# Every credential the code itself stores is flagged explicitly here by its
# full dotted path; add new ones when you add a credential setting.
_SECRET_SETTING_PATHS = frozenset(
    {
        "email.smtp.password",
        "email.imap.password",
        "square.access_token",
        "square.webhook_signature_key",
        "miab.admin_password",
        "miab.encryption_key",
        # Keys the guest ids (txwtf.core.guests): with it, a guest's device key
        # can be matched to its id.
        "guests.salt",
    }
)

# As a backstop, a var whose own name contains one of these is treated as
# secret wherever it sits in the tree. "passwd" is deliberately absent: the
# passwd_* settings are the password POLICY, not passwords.
_SECRET_SETTING_MARKERS = (
    "private_pem",
    "private_key",
    "signing_private",
    "_pem",
    "password",
    "client_secret",
    "secret_key",
    "access_key_secret",
    "access_token",
    "refresh_token",
    "api_key",
    "signature_key",
    "encryption_key",
)


def _is_secret_setting_var(var: Optional[str], parents: Sequence[str] = ()) -> bool:
    """Whether a setting holds a secret (signing keys / credentials).

    ``var`` is the setting's own name and ``parents`` the names above it, so
    ``("email", "smtp")`` and ``"password"`` is ``email.smtp.password``.

    Secret system settings must never be exposed through the owner/group
    settings tiers -- only the top-tier ``SettingRead``. Non-secret system
    settings remain readable at the lower tiers as before.
    """
    if not var:
        return False
    v = var.lower()
    if any(marker in v for marker in _SECRET_SETTING_MARKERS):
        return True
    path = ".".join([str(p).lower() for p in parents] + [v])
    return path in _SECRET_SETTING_PATHS


async def _setting_row(
    session: AsyncSession, var: str, parent_id: Optional[int]
) -> Optional[GlobalSettings]:
    """The settings row named ``var`` under ``parent_id``, or None.

    Two callers creating the same setting at once can leave two rows (tx.wtf
    had two root ``retention`` rows from 2026-02-11, which made every read
    raise "Multiple rows were found" and stopped the retention and traffic
    rollup jobs). The oldest row (lowest id) is the setting; reads and writes
    both go through here, so they agree on it, and a duplicate is logged.
    """
    statement = (
        select(GlobalSettings)
        .where(GlobalSettings.var == var, GlobalSettings.parent_id == parent_id)
        .order_by(GlobalSettings.id)
    )
    rows = (await session.exec(statement)).all()
    if len(rows) > 1:
        logger.warning(
            "settings: %d rows for %r under parent %s (ids %s); using id %s",
            len(rows),
            var,
            parent_id,
            [r.id for r in rows],
            rows[0].id,
        )
    return rows[0] if rows else None


async def get_setting_record(
    session: AsyncSession,
    *args,
    parent_id: Optional[int] = None,
    create: Optional[bool] = False,
    default: Optional[Any] = None,
    now: Optional[datetime] = None,
    check_ownership: Optional[bool] = True,
) -> GlobalSettings:
    """
    Get a setting record from the database.

    Permission logic:
    - SettingRead: Can read any setting (admin)
    - SettingReadAsOwner: Can read settings owned by current user
    - SettingReadAsGroup: Can read settings owned by users in groups where current user is admin
    """
    session_user_id = get_session_user(session)

    # Check permissions
    can_read_all = False
    can_read_owner = False
    can_read_group = False

    # Permission enforcement applies to CALLER-FACING reads (check_ownership=
    # True, the default). Internal/system reads pass check_ownership=False to
    # read non-secret global config regardless of the session's settings
    # permissions (federation/site config, etc.); those callers use fixed var
    # names, never user-controlled input. (Without this gate the fail-closed
    # authz denies internal config reads under low-privilege sessions.)
    if check_ownership:
        try:
            await authorize_database_session(session, PermissionCode.SettingRead)
            can_read_all = True
        except PermissionError:
            pass

        if not can_read_all:
            try:
                await authorize_database_session(
                    session, PermissionCode.SettingReadAsOwner
                )
                can_read_owner = True
            except PermissionError:
                pass

        if not can_read_all:
            try:
                await authorize_database_session(
                    session, PermissionCode.SettingReadAsGroup
                )
                can_read_group = True
            except PermissionError:
                pass

        if not can_read_all and not can_read_owner and not can_read_group:
            raise PermissionError(
                ErrorCode.AccessDenied, "No permission to read settings"
            )

    if now is None:
        now = datetime.now(timezone.utc)

    setting = None
    for idx, var in enumerate(args):
        if not valid_identifier(var):
            raise SettingsError(
                ErrorCode.InvalidIdentifier, "Invalid identifier " + var
            )
        val = None
        if idx == len(args) - 1:
            # Convert default value to string since GlobalSettings.val is VARCHAR
            val = str(default) if default is not None else None

        setting = await _setting_row(session, var, parent_id)

        # Check ownership permissions on the setting
        if setting is not None and check_ownership and not can_read_all:
            if can_read_owner and setting.user_id == session_user_id:
                pass  # Can read own settings
            elif (
                can_read_group
                and setting.user_id is not None
                and await _is_user_group_admin_of(
                    session, session_user_id, setting.user_id
                )
            ):
                pass  # Can read settings from users in groups where current user is admin
            elif setting.user_id is None:
                # SECURITY: SECRET system settings (federation/OIDC private
                # keys, SMTP credentials) require the TOP-tier SettingRead
                # permission — the owner/group tiers must NOT read them.
                # Non-secret system settings stay readable at the lower tiers
                # (restricting all of them broke legitimate readers).
                if _is_secret_setting_var(setting.var, args[:idx]):
                    raise PermissionError(
                        ErrorCode.AccessDenied, "No permission to read this setting"
                    )
                # non-secret unowned setting -> readable at owner/group tier
            elif can_read_owner or can_read_group:
                raise PermissionError(
                    ErrorCode.AccessDenied, "No permission to read this setting"
                )

        if setting is not None:
            setting.accessed_time = now
        if setting is None and create:
            # Lazy-default materialization: this is a system/global
            # setting (user wrote no value, we're filling in the default),
            # so it must NOT be owned by the requesting user. Stamping it
            # with the caller's user_id would make subsequent callers
            # unable to read it under SettingReadAsOwner.
            setting = await create_system_object(
                session,
                GlobalSettings,
                var=var,
                val=val,
                parent_id=parent_id,
                user_id=None,
                created_time=now,
                modified_time=now,
                accessed_time=now,
            )
        if create or setting is not None:
            await session.commit()
        if setting is None and not create:
            parent_id_str = ""
            if parent_id is not None:
                parent_id_str = "{}:".format(parent_id)
            raise SettingsError(
                ErrorCode.SettingDoesntExist,
                "{}{}".format(parent_id_str, ".".join(args[: idx + 1])),
            )
        parent_id = setting.id

    return setting


async def has_setting(
    session: AsyncSession, *args, parent_id: Optional[int] = None
) -> bool:
    """
    Returns whether args with parent id points to an existing record.

    Permission logic:
    - SettingHas: Can check any setting (admin)
    - SettingHasAsOwner: Can check settings owned by current user
    - SettingHasAsGroup: Can check settings owned by users in groups where current user is admin
    """
    session_user_id = get_session_user(session)

    # Check permissions
    can_check_all = False
    can_check_owner = False
    can_check_group = False

    try:
        await authorize_database_session(session, PermissionCode.SettingHas)
        can_check_all = True
    except PermissionError:
        pass

    if not can_check_all:
        try:
            await authorize_database_session(session, PermissionCode.SettingHasAsOwner)
            can_check_owner = True
        except PermissionError:
            pass

    if not can_check_all:
        try:
            await authorize_database_session(session, PermissionCode.SettingHasAsGroup)
            can_check_group = True
        except PermissionError:
            pass

    if not can_check_all and not can_check_owner and not can_check_group:
        raise PermissionError(ErrorCode.AccessDenied, "No permission to check settings")

    for idx, var in enumerate(args):
        setting = await _setting_row(session, var, parent_id)

        if setting is None:
            return False

        # Check ownership permissions
        if not can_check_all:
            if setting.user_id is None:
                # SECURITY: hide SECRET system settings (keys/creds) from the
                # owner/group tiers. Non-secret system settings remain visible.
                if _is_secret_setting_var(setting.var, args[:idx]):
                    return False
                # non-secret unowned -> present at owner/group tier
            elif can_check_owner and setting.user_id == session_user_id:
                pass  # Can check own settings
            elif (
                can_check_group
                and setting.user_id is not None
                and await _is_user_group_admin_of(
                    session, session_user_id, setting.user_id
                )
            ):
                pass  # Can check settings from users in groups where current user is admin
            elif can_check_owner or can_check_group:
                # Setting exists but user doesn't have permission to see it
                return False

        parent_id = setting.id
    return True


async def list_setting(
    session: AsyncSession, *args, parent_id: Optional[int] = None
) -> List[str]:
    """
    Returns a list of child vars for this setting.

    Permission logic:
    - SettingList: Can list any setting's children (admin)
    - SettingListAsOwner: Can list children of settings owned by current user
    - SettingListAsGroup: Can list children of settings owned by users in groups where current user is admin
    """
    session_user_id = get_session_user(session)

    # Check permissions
    can_list_all = False
    can_list_owner = False
    can_list_group = False

    try:
        await authorize_database_session(session, PermissionCode.SettingList)
        can_list_all = True
    except PermissionError:
        pass

    if not can_list_all:
        try:
            await authorize_database_session(session, PermissionCode.SettingListAsOwner)
            can_list_owner = True
        except PermissionError:
            pass

    if not can_list_all:
        try:
            await authorize_database_session(session, PermissionCode.SettingListAsGroup)
            can_list_group = True
        except PermissionError:
            pass

    if not can_list_all and not can_list_owner and not can_list_group:
        raise PermissionError(ErrorCode.AccessDenied, "No permission to list settings")

    retval = []
    # Use check_ownership=False since we'll filter ourselves based on permissions
    setting = await get_setting_record(
        session, *args, parent_id=parent_id, check_ownership=False
    )
    if setting is None:
        return retval

    statement = select(GlobalSettings).where(GlobalSettings.parent_id == setting.id)
    results = await session.exec(statement)
    children = None
    try:
        children = results.all()
    except NoResultFound:
        pass

    if children is not None:
        for child in children:
            # Filter based on ownership permissions
            if not can_list_all:
                if child.user_id is None:
                    # SECURITY: exclude SECRET system settings (keys/creds)
                    # from owner/group-tier listings; non-secret system
                    # settings are listed as before.
                    if not _is_secret_setting_var(child.var, args):
                        retval.append(child.var)
                elif can_list_owner and child.user_id == session_user_id:
                    retval.append(child.var)
                elif (
                    can_list_group
                    and child.user_id is not None
                    and await _is_user_group_admin_of(
                        session, session_user_id, child.user_id
                    )
                ):
                    retval.append(child.var)
                # If neither, don't include this child
            else:
                retval.append(child.var)
    return retval


async def set_setting(
    session: AsyncSession,
    *args,
    parent_id: Optional[int] = None,
    now: Optional[datetime] = None,
    do_commit: Optional[bool] = True,
) -> GlobalSettings:
    """
    Sets a setting to the global settings table.

    Permission logic:
    - SettingSet: Can set any setting (admin)
    - SettingsSetAsOwner: Can create new settings or set settings owned by current user
    - SettingsSetAsGroup: Can create new settings or set settings owned by users in groups where current user is admin
    """
    session_user_id = get_session_user(session)

    # Check permissions
    can_set_all = False
    can_set_owner = False
    can_set_group = False

    try:
        await authorize_database_session(session, PermissionCode.SettingSet)
        can_set_all = True
    except PermissionError:
        pass

    if not can_set_all:
        try:
            await authorize_database_session(session, PermissionCode.SettingsSetAsOwner)
            can_set_owner = True
        except PermissionError:
            pass

    if not can_set_all:
        try:
            await authorize_database_session(session, PermissionCode.SettingsSetAsGroup)
            can_set_group = True
        except PermissionError:
            pass

    if not can_set_all and not can_set_owner and not can_set_group:
        raise PermissionError(ErrorCode.AccessDenied, "No permission to set settings")

    var = args[:-1]
    value = str(args[-1])

    # First check if the setting exists to determine if this is create or update
    existing_setting = None
    try:
        existing_setting = await get_setting_record(
            session, *var, parent_id=parent_id, create=False, check_ownership=False
        )
    except SettingsError:
        pass  # Setting doesn't exist, will be created

    # Check ownership permissions for existing settings
    if existing_setting is not None and not can_set_all:
        if can_set_owner and existing_setting.user_id == session_user_id:
            pass  # Can set own settings
        elif (
            can_set_group
            and existing_setting.user_id is not None
            and await _is_user_group_admin_of(
                session, session_user_id, existing_setting.user_id
            )
        ):
            pass  # Can set settings from users in groups where current user is admin
        elif can_set_owner or can_set_group:
            raise PermissionError(
                ErrorCode.AccessDenied, "No permission to modify this setting"
            )

    # Now get or create the setting
    setting = await get_setting_record(
        session,
        *var,
        parent_id=parent_id,
        create=True,
        default=value,
        now=now,
        check_ownership=False,  # We already checked ownership above
    )

    # SECURITY (settings tiers): stamp a setting NEWLY created by a non-admin
    # (owner/group tier) caller as owned by that caller. Reads restrict
    # system/unowned settings (user_id IS NULL) to the top-tier SettingRead, so
    # without this an owner-tier user could never read back a setting they just
    # created. Admin/system callers (can_set_all) leave user_id=None, keeping
    # system settings (e.g. federation/OIDC keys, SMTP creds) unowned and thus
    # readable only via the top tier.
    dirty = False
    if (
        setting is not None
        and existing_setting is None
        and not can_set_all
        and setting.user_id is None
        and session_user_id
    ):
        setting.user_id = session_user_id
        dirty = True

    if setting is not None and setting.val != value:
        setting.val = value
        setting.modified_time = datetime.now(timezone.utc)
        dirty = True

    if setting is not None and dirty and do_commit:
        await session.commit()
    return setting


async def get_setting(
    session: AsyncSession,
    *args,
    default: Optional[Any] = None,
    parent_id: Optional[int] = None,
    check_ownership: bool = True,
) -> str:
    create = False
    if default is not None:
        create = True
    setting = await get_setting_record(
        session,
        *args,
        parent_id=parent_id,
        default=default,
        create=create,
        check_ownership=check_ownership,
    )
    if setting is not None:
        return setting.val
    return None


async def get_site_logo(session: AsyncSession, default: Optional[Any] = SITE_LOGO):
    """Get the site logo URL from settings."""
    return await get_setting(session, "site_logo", default=default)


async def set_site_logo(session: AsyncSession, url: str, do_commit: bool = True):
    """Set the site logo URL in settings."""
    await authorize_database_session(session, PermissionCode.SiteLogoSet)
    return await set_setting(session, "site_logo", url, do_commit=do_commit)


async def get_site_logo_small(
    session: AsyncSession, default: Optional[Any] = SITE_LOGO_SMALL
):
    """Get the small site logo URL from settings."""
    return await get_setting(session, "site_logo_small", default=default)


async def set_site_logo_small(session: AsyncSession, url: str, do_commit: bool = True):
    """Set the small site logo URL in settings."""
    await authorize_database_session(session, PermissionCode.SiteLogoSmallSet)
    return await set_setting(session, "site_logo_small", url, do_commit=do_commit)


async def get_site_logo_file_id(
    session: AsyncSession, default: Optional[int] = None
) -> Optional[int]:
    """Get the site logo file ID from settings."""
    try:
        value = await get_setting(session, "site_logo_file_id", default=default)
        if value is None or value == "None":
            return None
        return int(value)
    except (SettingsError, ValueError, TypeError):
        return None


async def set_site_logo_file_id(
    session: AsyncSession, file_id: Optional[int], do_commit: bool = True
):
    """
    Set the site logo as a reference to a UserFile.

    Permission logic:
    - Requires SiteLogoSet permission

    Args:
        session: Database session
        file_id: The UserFile ID to use as the logo, or None to clear
        do_commit: Whether to commit the transaction
    """
    await authorize_database_session(session, PermissionCode.SiteLogoSet)

    # Validate file exists if provided
    if file_id is not None:
        stmt = select(UserFile).where(UserFile.id == file_id)
        result = await session.exec(stmt)
        file_obj = result.first()
        if not file_obj:
            raise SettingsError(ErrorCode.FileNotFound, f"UserFile {file_id} not found")

    return await set_setting(
        session,
        "site_logo_file_id",
        str(file_id) if file_id is not None else None,
        do_commit=do_commit,
    )


async def get_site_logo_small_file_id(
    session: AsyncSession, default: Optional[int] = None
) -> Optional[int]:
    """Get the small site logo file ID from settings."""
    try:
        value = await get_setting(session, "site_logo_small_file_id", default=default)
        if value is None or value == "None":
            return None
        return int(value)
    except (SettingsError, ValueError, TypeError):
        return None


async def set_site_logo_small_file_id(
    session: AsyncSession, file_id: Optional[int], do_commit: bool = True
):
    """
    Set the small site logo as a reference to a UserFile.

    Permission logic:
    - Requires SiteLogoSmallSet permission

    Args:
        session: Database session
        file_id: The UserFile ID to use as the small logo, or None to clear
        do_commit: Whether to commit the transaction
    """
    await authorize_database_session(session, PermissionCode.SiteLogoSmallSet)

    # Validate file exists if provided
    if file_id is not None:
        stmt = select(UserFile).where(UserFile.id == file_id)
        result = await session.exec(stmt)
        file_obj = result.first()
        if not file_obj:
            raise SettingsError(ErrorCode.InvalidInput, f"UserFile {file_id} not found")

    return await set_setting(
        session,
        "site_logo_small_file_id",
        str(file_id) if file_id is not None else None,
        do_commit=do_commit,
    )


async def get_login_hero_file_id(
    session: AsyncSession, default: Optional[int] = None
) -> Optional[int]:
    """Get the login hero file ID from settings."""
    try:
        value = await get_setting(session, "login_hero_file_id", default=default)
        if value is None or value == "None":
            return None
        return int(value)
    except (SettingsError, ValueError, TypeError):
        return None


async def set_login_hero_file_id(
    session: AsyncSession, file_id: Optional[int], do_commit: bool = True
):
    """
    Set the login hero as a reference to a UserFile.

    The login hero is the per-instance background image rendered behind the
    login form. It mirrors the site-logo file mechanism.

    Permission logic:
    - Requires SiteSettingSet permission

    Args:
        session: Database session
        file_id: The UserFile ID to use as the login hero, or None to clear
        do_commit: Whether to commit the transaction
    """
    await authorize_database_session(session, PermissionCode.SiteSettingSet)

    # Validate file exists if provided
    if file_id is not None:
        stmt = select(UserFile).where(UserFile.id == file_id)
        result = await session.exec(stmt)
        file_obj = result.first()
        if not file_obj:
            raise SettingsError(ErrorCode.FileNotFound, f"UserFile {file_id} not found")

    return await set_setting(
        session,
        "login_hero_file_id",
        str(file_id) if file_id is not None else None,
        do_commit=do_commit,
    )


async def get_login_hero_url(session: AsyncSession, default: Optional[Any] = None):
    """Get the login hero URL string (a direct, public image URL).

    Returns ``default`` when unset. get_setting only auto-creates (and so avoids
    raising SettingDoesntExist) when its own default is non-None, so we catch it
    here rather than force-create a row -- and this keeps the public
    /social/site-info endpoint from 500-ing when no hero URL is configured.
    """
    try:
        value = await get_setting(session, "login_hero_url", default=default)
    except SettingsError:
        return default
    if value is None or value == "None" or value == "":
        return default
    return value


async def set_login_hero_url(
    session: AsyncSession, url: Optional[str], do_commit: bool = True
):
    """Set the login hero as a direct URL string.

    This mirrors the site-logo STRING setter (set_site_logo). A string URL is
    the reliable path on deployments whose object storage exposes no
    browser-reachable public URL: there login_hero_file_id -> storage.get_url()
    resolves to None (the object store is internal, no TXWTF_STORAGE_S3_PUBLIC_URL), so a
    file-only hero never renders. When set (non-empty) it takes precedence over
    login_hero_file_id. Pass None/"" to clear it and fall back to the file.
    """
    await authorize_database_session(session, PermissionCode.SiteSettingSet)
    return await set_setting(session, "login_hero_url", url, do_commit=do_commit)


# Default site title and description
SITE_TITLE = "tx.wtf"
SITE_DESCRIPTION = "carpe pecuniam"


async def get_site_title(session: AsyncSession, default: Optional[Any] = SITE_TITLE):
    """Get the site title from settings."""
    return await get_setting(session, "site_title", default=default)


async def set_site_title(session: AsyncSession, title: str, do_commit: bool = True):
    """Set the site title in settings."""
    await authorize_database_session(session, PermissionCode.SiteTitleSet)
    return await set_setting(session, "site_title", title, do_commit=do_commit)


async def get_site_description(
    session: AsyncSession, default: Optional[Any] = SITE_DESCRIPTION
):
    """Get the site description from settings."""
    return await get_setting(session, "site_description", default=default)


async def set_site_description(
    session: AsyncSession, description: str, do_commit: bool = True
):
    """Set the site description in settings."""
    await authorize_database_session(session, PermissionCode.SiteDescriptionSet)
    return await set_setting(
        session, "site_description", description, do_commit=do_commit
    )


# Default site theme preset key (empty = the frontend's built-in default). The
# frontend applies THEME_PRESETS[site_default_theme] for visitors with no saved
# theme in localStorage, so a deployment can set its own default palette.
SITE_DEFAULT_THEME = ""


async def get_site_default_theme(
    session: AsyncSession, default: Optional[Any] = SITE_DEFAULT_THEME
):
    """Get the site's default theme preset key from settings."""
    return await get_setting(session, "site_default_theme", default=default)


async def set_site_default_theme(
    session: AsyncSession, theme: str, do_commit: bool = True
):
    """Set the site's default theme preset key."""
    await authorize_database_session(session, PermissionCode.SiteSettingSet)
    return await set_setting(session, "site_default_theme", theme, do_commit=do_commit)


async def get_default_avatar(session: AsyncSession, default: Optional[Any] = AVATAR):
    return await get_setting(session, "default_avatar", default=default)


async def resolve_user_avatar_url(
    session: AsyncSession, user: "User", storage_base_url: str = "/uploads"
) -> Optional[str]:
    """
    Resolve the avatar URL for a user.

    Priority:
    1. avatar_file_id -> resolve from UserFile (if not deleted)
    2. avatar_url -> use directly (legacy)
    3. default global avatar attachment (if configured)
    4. default avatar setting URL

    Args:
        session: Database session
        user: User object
        storage_base_url: Base URL for file storage

    Returns:
        Resolved avatar URL or None
    """
    from txwtf.core.model import UserFile

    # If user has avatar_file_id, resolve it
    if user.avatar_file_id:
        stmt = select(UserFile).where(
            UserFile.id == user.avatar_file_id,
        )
        result = await session.exec(stmt)
        user_file = result.first()
        if user_file and not user_file.deleted:
            if user_file.cached_url:
                return user_file.cached_url
            return f"{storage_base_url}/{user_file.storage_key}"
        # If avatar file is deleted, fall through to defaults

    # Fall back to avatar_url (legacy)
    if user.avatar_url:
        return user.avatar_url

    # Try to get global default avatar file
    global_avatar = await get_default_global_avatar_file(session, storage_base_url)
    if global_avatar:
        return global_avatar

    # Fall back to default avatar URL
    return await get_default_avatar(session)


async def resolve_user_card_image_url(
    session: AsyncSession, user: "User", storage_base_url: str = "/uploads"
) -> Optional[str]:
    """
    Resolve the card image URL for a user.

    Priority:
    1. card_image_file_id -> resolve from UserFile (if not deleted)
    2. card_image_url -> use directly (legacy)
    3. None (default to theme background)

    Args:
        session: Database session
        user: User object
        storage_base_url: Base URL for file storage

    Returns:
        Resolved card image URL or None (use theme color)
    """
    from txwtf.core.model import UserFile

    # If user has card_image_file_id, resolve it
    if user.card_image_file_id:
        stmt = select(UserFile).where(
            UserFile.id == user.card_image_file_id,
        )
        result = await session.exec(stmt)
        user_file = result.first()
        if user_file and not user_file.deleted:
            if user_file.cached_url:
                return user_file.cached_url
            return f"{storage_base_url}/{user_file.storage_key}"
        # If card image file is deleted, fall through to defaults

    # Fall back to card_image_url (legacy)
    if user.card_image_url:
        return user.card_image_url

    # Return None to indicate theme background should be used
    return None


async def resolve_user_header_image_url(
    session: AsyncSession, user: "User", storage_base_url: str = "/uploads"
) -> Optional[str]:
    """
    Resolve the header image URL for a user.

    Priority:
    1. header_image_file_id -> resolve from UserFile (if not deleted)
    2. header_image_url -> use directly (legacy)
    3. None (default to theme background)

    Args:
        session: Database session
        user: User object
        storage_base_url: Base URL for file storage

    Returns:
        Resolved header image URL or None (use theme color)
    """
    from txwtf.core.model import UserFile

    # If user has header_image_file_id, resolve it
    if user.header_image_file_id:
        stmt = select(UserFile).where(
            UserFile.id == user.header_image_file_id,
        )
        result = await session.exec(stmt)
        user_file = result.first()
        if user_file and not user_file.deleted:
            if user_file.cached_url:
                return user_file.cached_url
            return f"{storage_base_url}/{user_file.storage_key}"
        # If header image file is deleted, fall through to defaults

    # Fall back to header_image_url (legacy)
    if user.header_image_url:
        return user.header_image_url

    # Return None to indicate theme background should be used
    return None


async def resolve_user_profile_bg_url(
    session: AsyncSession, user: "User", storage_base_url: str = "/uploads"
) -> Optional[str]:
    """
    Resolve the profile screen background URL for a user.

    Priority:
    1. profile_bg_file_id -> resolve from UserFile (if not deleted)
    2. profile_bg_url -> use directly (legacy)
    3. None (default to theme background)

    Args:
        session: Database session
        user: User object
        storage_base_url: Base URL for file storage

    Returns:
        Resolved profile background URL or None (use theme color)
    """
    from txwtf.core.model import UserFile

    # If user has profile_bg_file_id, resolve it
    if user.profile_bg_file_id:
        stmt = select(UserFile).where(
            UserFile.id == user.profile_bg_file_id,
        )
        result = await session.exec(stmt)
        user_file = result.first()
        if user_file and not user_file.deleted:
            if user_file.cached_url:
                return user_file.cached_url
            return f"{storage_base_url}/{user_file.storage_key}"
        # If profile bg file is deleted, fall through to defaults

    # Fall back to profile_bg_url (legacy)
    if user.profile_bg_url:
        return user.profile_bg_url

    # Return None to indicate theme background should be used
    return None


async def get_default_global_avatar_file(
    session: AsyncSession, storage_base_url: str = "/uploads"
) -> Optional[str]:
    """
    Get the default global avatar file URL.

    This looks for a global setting that references a UserFile that's marked as global.

    Returns:
        URL to the global avatar file or None
    """
    from txwtf.core.model import UserFile

    # Prefer the site logo file id, fall back to the legacy default avatar setting
    avatar_file_id = await get_site_logo_file_id(session, default=None)
    if not avatar_file_id:
        try:
            legacy_file_id = await get_setting(
                session, "default_avatar_file_id", default=None
            )
        except SettingsError as exc:
            if exc._code != ErrorCode.SettingDoesntExist:
                raise
            legacy_file_id = None
        if legacy_file_id:
            avatar_file_id = legacy_file_id

    if avatar_file_id:
        try:
            stmt = select(UserFile).where(
                UserFile.id == int(avatar_file_id),
                UserFile.deleted == False,
                UserFile.is_global == True,
            )
            result = await session.exec(stmt)
            user_file = result.first()
            if user_file:
                if user_file.cached_url:
                    return user_file.cached_url
                return f"{storage_base_url}/{user_file.storage_key}"
        except (ValueError, TypeError):
            pass

    return None


async def get_default_card_image(
    session: AsyncSession, default: Optional[Any] = CARD_IMAGE
):
    return await get_setting(session, "default_card", default=default)


async def get_default_header_image(
    session: AsyncSession, default: Optional[Any] = HEADER_IMAGE
):
    return await get_setting(session, "default_header", default=default)


async def get_password_special_symbols(
    session: AsyncSession, default: Optional[Any] = PASSWORD_SPECIAL_SYMBOLS
):
    return await get_setting(session, "passwd_special_symbols", default=default)


async def get_password_min_length(
    session: AsyncSession, default: Optional[Any] = PASSWORD_MINIMUM_LENGTH
):
    return int(await get_setting(session, "passwd_minimum_length", default=default))


async def get_password_max_length(
    session: AsyncSession, default: Optional[Any] = PASSWORD_MAXIMUM_LENGTH
):
    return int(await get_setting(session, "passwd_maximum_length", default=default))


async def get_password_special_symbols_enabled(
    session: AsyncSession, default: Optional[Any] = PASSWORD_SPECIAL_SYMBOLS_ENABLED
):
    return int(
        await get_setting(session, "passwd_special_sym_enabled", default=default)
    )


async def get_password_min_length_enabled(
    session: AsyncSession, default: Optional[Any] = PASSWORD_MINIMUM_LENGTH_ENABLED
):
    return int(
        await get_setting(session, "passwd_minimum_len_enabled", default=default)
    )


async def get_password_max_length_enabled(
    session: AsyncSession, default: Optional[Any] = PASSWORD_MAXIMUM_LENGTH_ENABLED
):
    return int(
        await get_setting(session, "passwd_maximum_len_enabled", default=default)
    )


async def get_password_digit_enabled(
    session: AsyncSession, default: Optional[Any] = PASSWORD_DIGIT_ENABLED
):
    return int(await get_setting(session, "passwd_digit_enabled", default=default))


async def get_password_upper_enabled(
    session: AsyncSession, default: Optional[Any] = PASSWORD_UPPER_ENABLED
):
    return int(await get_setting(session, "passwd_upper_enabled", default=default))


async def get_password_lower_enabled(
    session: AsyncSession, default: Optional[Any] = PASSWORD_LOWER_ENABLED
):
    return int(await get_setting(session, "passwd_lower_enabled", default=default))


async def set_default_avatar(session: AsyncSession, url: str, do_commit: bool = True):
    """Set the default avatar URL."""
    await authorize_database_session(session, PermissionCode.SiteDefaultAvatarSet)
    return await set_setting(session, "default_avatar", url, do_commit=do_commit)


async def set_default_card_image(
    session: AsyncSession, url: str, do_commit: bool = True
):
    """Set the default card image URL."""
    await authorize_database_session(session, PermissionCode.SiteDefaultCardImageSet)
    return await set_setting(session, "default_card", url, do_commit=do_commit)


async def set_default_header_image(
    session: AsyncSession, url: str, do_commit: bool = True
):
    """Set the default header image URL."""
    await authorize_database_session(session, PermissionCode.SiteDefaultHeaderImageSet)
    return await set_setting(session, "default_header", url, do_commit=do_commit)


async def set_password_special_symbols(
    session: AsyncSession, symbols: str, do_commit: bool = True
):
    """Set the password special symbols."""
    await authorize_database_session(
        session, PermissionCode.SitePasswordSpecialSymbolsSet
    )
    return await set_setting(
        session, "passwd_special_symbols", symbols, do_commit=do_commit
    )


async def set_password_min_length(
    session: AsyncSession, length: int, do_commit: bool = True
):
    """Set the minimum password length."""
    await authorize_database_session(session, PermissionCode.SitePasswordMinLengthSet)
    return await set_setting(
        session, "passwd_minimum_length", length, do_commit=do_commit
    )


async def set_password_max_length(
    session: AsyncSession, length: int, do_commit: bool = True
):
    """Set the maximum password length."""
    await authorize_database_session(session, PermissionCode.SitePasswordMaxLengthSet)
    return await set_setting(
        session, "passwd_maximum_length", length, do_commit=do_commit
    )


async def set_password_special_symbols_enabled(
    session: AsyncSession, enabled: int, do_commit: bool = True
):
    """Set whether password special symbols are required."""
    await authorize_database_session(
        session, PermissionCode.SitePasswordSpecialSymbolsEnabledSet
    )
    return await set_setting(
        session, "passwd_special_sym_enabled", enabled, do_commit=do_commit
    )


async def set_password_min_length_enabled(
    session: AsyncSession, enabled: int, do_commit: bool = True
):
    """Set whether minimum password length is enforced."""
    await authorize_database_session(
        session, PermissionCode.SitePasswordMinLengthEnabledSet
    )
    return await set_setting(
        session, "passwd_minimum_len_enabled", enabled, do_commit=do_commit
    )


async def set_password_max_length_enabled(
    session: AsyncSession, enabled: int, do_commit: bool = True
):
    """Set whether maximum password length is enforced."""
    await authorize_database_session(
        session, PermissionCode.SitePasswordMaxLengthEnabledSet
    )
    return await set_setting(
        session, "passwd_maximum_len_enabled", enabled, do_commit=do_commit
    )


async def set_password_digit_enabled(
    session: AsyncSession, enabled: int, do_commit: bool = True
):
    """Set whether password digit is required."""
    await authorize_database_session(
        session, PermissionCode.SitePasswordDigitEnabledSet
    )
    return await set_setting(
        session, "passwd_digit_enabled", enabled, do_commit=do_commit
    )


async def set_password_upper_enabled(
    session: AsyncSession, enabled: int, do_commit: bool = True
):
    """Set whether password uppercase is required."""
    await authorize_database_session(
        session, PermissionCode.SitePasswordUpperEnabledSet
    )
    return await set_setting(
        session, "passwd_upper_enabled", enabled, do_commit=do_commit
    )


async def set_password_lower_enabled(
    session: AsyncSession, enabled: int, do_commit: bool = True
):
    """Set whether password lowercase is required."""
    await authorize_database_session(
        session, PermissionCode.SitePasswordLowerEnabledSet
    )
    return await set_setting(
        session, "passwd_lower_enabled", enabled, do_commit=do_commit
    )


async def get_system_timezone(
    session: AsyncSession, default: Optional[Any] = SYSTEM_TIMEZONE
) -> str:
    """Get the system timezone setting (e.g., 'UTC', 'America/New_York')."""
    return str(await get_setting(session, "system_timezone", default=default))


async def set_system_timezone(
    session: AsyncSession, timezone_str: str, do_commit: bool = True
):
    """Set the system timezone (e.g., 'UTC', 'America/New_York').

    This setting is used for displaying dates/times in the frontend
    and for scheduling operations.
    """
    await authorize_database_session(session, PermissionCode.SiteTimezoneSet)
    return await set_setting(
        session, "system_timezone", timezone_str, do_commit=do_commit
    )


# ==================== Background Settings ====================


async def get_background_mode(
    session: AsyncSession, default: Optional[str] = BACKGROUND_MODE
) -> str:
    """Get the background mode setting.

    Returns one of: 'webgl', 'attachment', or 'theme'.
    """
    return str(await get_setting(session, "background", "mode", default=default))


async def set_background_mode(session: AsyncSession, mode: str, do_commit: bool = True):
    """Set the background mode.

    Args:
        mode: One of 'webgl', 'attachment', or 'theme'

    Raises:
        ValueError: If mode is not valid
    """
    if mode not in VALID_BACKGROUND_MODES:
        raise ValueError(
            f"Invalid background mode: {mode}. "
            f"Must be one of: {', '.join(VALID_BACKGROUND_MODES)}"
        )
    await authorize_database_session(session, PermissionCode.SiteSettingSet)
    return await set_setting(session, "background", "mode", mode, do_commit=do_commit)


async def get_background_webgl_type(
    session: AsyncSession, default: Optional[str] = BACKGROUND_WEBGL_TYPE
) -> str:
    """Get the WebGL background type (e.g., 'earth')."""
    return str(
        await get_setting(session, "background", "webgl", "type", default=default)
    )


async def set_background_webgl_type(
    session: AsyncSession, webgl_type: str, do_commit: bool = True
):
    """Set the WebGL background type.

    Args:
        webgl_type: The WebGL background type (e.g., 'earth')

    Raises:
        ValueError: If type is not valid
    """
    if webgl_type not in VALID_BACKGROUND_WEBGL_TYPES:
        raise ValueError(
            f"Invalid WebGL background type: {webgl_type}. "
            f"Must be one of: {', '.join(VALID_BACKGROUND_WEBGL_TYPES)}"
        )
    await authorize_database_session(session, PermissionCode.SiteSettingSet)
    return await set_setting(
        session, "background", "webgl", "type", webgl_type, do_commit=do_commit
    )


async def get_background_attachment_id(
    session: AsyncSession, default: Optional[int] = None
) -> Optional[int]:
    """Get the UserFile ID for attachment background."""
    from .errors import SettingsError

    try:
        val = await get_setting(
            session,
            "background",
            "attachment",
            "id",
            default=str(default) if default is not None else "",
        )
        if val is None or val == "None" or val == "":
            return None
        return int(val)
    except (ValueError, TypeError, SettingsError):
        return None


async def set_background_attachment_id(
    session: AsyncSession, attachment_id: Optional[int], do_commit: bool = True
):
    """Set the UserFile ID for attachment background.

    Args:
        attachment_id: The UserFile ID, or None to clear
    """
    await authorize_database_session(session, PermissionCode.SiteSettingSet)
    return await set_setting(
        session,
        "background",
        "attachment",
        "id",
        str(attachment_id) if attachment_id is not None else "",
        do_commit=do_commit,
    )


async def get_background_attachment_fit(
    session: AsyncSession, default: Optional[str] = BACKGROUND_ATTACHMENT_FIT
) -> str:
    """Get the attachment background fit mode.

    Returns one of: 'fill', 'cover', 'contain', or 'tile'.
    """
    return str(
        await get_setting(session, "background", "attachment", "fit", default=default)
    )


async def set_background_attachment_fit(
    session: AsyncSession, fit: str, do_commit: bool = True
):
    """Set the attachment background fit mode.

    Args:
        fit: One of 'fill', 'cover', 'contain', or 'tile'

    Raises:
        ValueError: If fit mode is not valid
    """
    if fit not in VALID_BACKGROUND_ATTACHMENT_FITS:
        raise ValueError(
            f"Invalid attachment fit mode: {fit}. "
            f"Must be one of: {', '.join(VALID_BACKGROUND_ATTACHMENT_FITS)}"
        )
    await authorize_database_session(session, PermissionCode.SiteSettingSet)
    return await set_setting(
        session, "background", "attachment", "fit", fit, do_commit=do_commit
    )


async def get_background_videos_ids(
    session: AsyncSession, default: Optional[List[int]] = None
) -> List[int]:
    """Get the list of UserFile IDs for the videos background.

    Stored as a comma-separated string; a random one is chosen per page load
    on the client. Tolerates junk entries like get_background_attachment_id.
    """
    from .errors import SettingsError

    try:
        val = await get_setting(
            session,
            "background",
            "videos",
            "ids",
            default="",
        )
    except (ValueError, TypeError, SettingsError):
        return list(default) if default is not None else []

    if val is None or val == "None" or val == "":
        return list(default) if default is not None else []

    ids: List[int] = []
    for part in str(val).split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.append(int(part))
        except (ValueError, TypeError):
            continue
    return ids


async def set_background_videos_ids(
    session: AsyncSession, ids: Optional[List[int]], do_commit: bool = True
):
    """Set the list of UserFile IDs for the videos background.

    Args:
        ids: A list of UserFile IDs, or None/[] to clear
    """
    await authorize_database_session(session, PermissionCode.SiteSettingSet)
    csv = ",".join(str(int(i)) for i in ids) if ids else ""
    return await set_setting(
        session,
        "background",
        "videos",
        "ids",
        csv,
        do_commit=do_commit,
    )


async def get_background_videos_fit(
    session: AsyncSession, default: Optional[str] = BACKGROUND_VIDEOS_FIT
) -> str:
    """Get the videos background fit mode.

    Returns one of: 'fill', 'cover', 'contain', or 'tile'.
    """
    return str(
        await get_setting(session, "background", "videos", "fit", default=default)
    )


async def set_background_videos_fit(
    session: AsyncSession, fit: str, do_commit: bool = True
):
    """Set the videos background fit mode.

    Args:
        fit: One of 'fill', 'cover', 'contain', or 'tile'

    Raises:
        ValueError: If fit mode is not valid
    """
    if fit not in VALID_BACKGROUND_ATTACHMENT_FITS:
        raise ValueError(
            f"Invalid videos fit mode: {fit}. "
            f"Must be one of: {', '.join(VALID_BACKGROUND_ATTACHMENT_FITS)}"
        )
    await authorize_database_session(session, PermissionCode.SiteSettingSet)
    return await set_setting(
        session, "background", "videos", "fit", fit, do_commit=do_commit
    )


async def get_background_videos_cycle(
    session: AsyncSession, default: Optional[Any] = BACKGROUND_VIDEOS_CYCLE
) -> bool:
    """Get whether the videos background cycles through the pool in-session.

    When False (default) the client picks one random video per page load and
    loops it. When True the client plays through the pool, advancing to the next
    video when the current one ends. Stored as 0/1.
    """
    return bool(
        int(
            await get_setting(session, "background", "videos", "cycle", default=default)
        )
    )


async def set_background_videos_cycle(
    session: AsyncSession, cycle: bool, do_commit: bool = True
):
    """Set whether the videos background cycles through the pool in-session.

    Args:
        cycle: True to cycle through videos during a session, False to pick one
               random video per page load (the default).
    """
    await authorize_database_session(session, PermissionCode.SiteSettingSet)
    return await set_setting(
        session,
        "background",
        "videos",
        "cycle",
        1 if cycle else 0,
        do_commit=do_commit,
    )


async def get_background_settings(session: AsyncSession) -> Dict[str, Any]:
    """Get all background settings as a dictionary.

    Returns:
        Dictionary with keys: mode, webgl_type, attachment_id, attachment_fit,
        video_ids, videos_fit, videos_cycle
    """
    mode = await get_background_mode(session)
    webgl_type = await get_background_webgl_type(session)
    attachment_id = await get_background_attachment_id(session)
    attachment_fit = await get_background_attachment_fit(session)
    video_ids = await get_background_videos_ids(session)
    videos_fit = await get_background_videos_fit(session)
    videos_cycle = await get_background_videos_cycle(session)

    return {
        "mode": mode,
        "webgl_type": webgl_type,
        "attachment_id": attachment_id,
        "attachment_fit": attachment_fit,
        "video_ids": video_ids,
        "videos_fit": videos_fit,
        "videos_cycle": videos_cycle,
    }


# ======================================
# User Preference Functions
# ======================================


async def get_user_preference(
    session: AsyncSession, user_id: int, key: str, default: Optional[str] = None
) -> Optional[str]:
    """Get a user preference value.

    Args:
        session: Database session
        user_id: User ID
        key: Preference key
        default: Default value if preference not set

    Returns:
        The preference value, or default if not set
    """
    statement = select(UserPreference).where(
        UserPreference.user_id == user_id, UserPreference.key == key
    )
    results = await session.exec(statement)
    try:
        pref = results.one()
        return pref.value
    except NoResultFound:
        return default


async def set_user_preference(
    session: AsyncSession, user_id: int, key: str, value: str, do_commit: bool = True
) -> UserPreference:
    """Set a user preference value.

    Args:
        session: Database session
        user_id: User ID
        key: Preference key
        value: Preference value
        do_commit: Whether to commit the transaction

    Returns:
        The created or updated UserPreference record
    """
    session_user_id = get_session_user(session)

    # Users can only set their own preferences, unless admin
    if session_user_id != user_id:
        await authorize_database_session(session, PermissionCode.SettingSet)

    statement = select(UserPreference).where(
        UserPreference.user_id == user_id, UserPreference.key == key
    )
    results = await session.exec(statement)
    try:
        pref = results.one()
        pref.value = value
        pref.modified_time = datetime.now(timezone.utc)
    except NoResultFound:
        pref = UserPreference(
            user_id=user_id,
            key=key,
            value=value,
            created_time=datetime.now(timezone.utc),
        )
        session.add(pref)

    if do_commit:
        await session.commit()
        await session.refresh(pref)

    return pref


async def delete_user_preference(
    session: AsyncSession, user_id: int, key: str, do_commit: bool = True
) -> bool:
    """Delete a user preference.

    Args:
        session: Database session
        user_id: User ID
        key: Preference key
        do_commit: Whether to commit the transaction

    Returns:
        True if deleted, False if not found
    """
    session_user_id = get_session_user(session)

    # Users can only delete their own preferences, unless admin
    if session_user_id != user_id:
        await authorize_database_session(session, PermissionCode.SettingSet)

    statement = select(UserPreference).where(
        UserPreference.user_id == user_id, UserPreference.key == key
    )
    results = await session.exec(statement)
    try:
        pref = results.one()
        await session.delete(pref)
        if do_commit:
            await session.commit()
        return True
    except NoResultFound:
        return False


async def get_all_user_preferences(
    session: AsyncSession, user_id: int
) -> Dict[str, str]:
    """Get all preferences for a user.

    Args:
        session: Database session
        user_id: User ID

    Returns:
        Dictionary of preference key -> value
    """
    statement = select(UserPreference).where(UserPreference.user_id == user_id)
    results = await session.exec(statement)
    prefs = results.all()
    return {p.key: p.value for p in prefs}


async def get_effective_setting(
    session: AsyncSession, user_id: int, key: str, default: Optional[str] = None
) -> Optional[str]:
    """Get the resolved (effective) value of a setting for a user.

    Resolves a setting value by checking a cascading hierarchy of sources:

    1. **User Preference** (highest priority) - Value set by this specific user
    2. **Site-Wide Setting** - Global default configured by administrators
    3. **Provided Default** (lowest priority) - Fallback value from caller

    This pattern is useful for settings that can be customized per-user but
    should have sensible site-wide defaults (e.g., theme, timezone, locale,
    notification preferences, display options).

    Example:
        - Site admin sets 'theme' to 'dark' (site-wide default)
        - User A sets their 'theme' preference to 'light'
        - User B has no preference set

        Results:
        - get_effective_setting(session, user_a_id, 'theme') -> 'light'
        - get_effective_setting(session, user_b_id, 'theme') -> 'dark'
        - get_effective_setting(session, user_c_id, 'missing', 'fallback') -> 'fallback'

    Args:
        session: Database session
        user_id: User ID to check preferences for
        key: Setting key (must be a valid identifier: [_a-zA-Z][_a-zA-Z0-9]*)
        default: Fallback value if neither user preference nor site setting exists

    Returns:
        The resolved setting value from the highest-priority source,
        or None if no value exists at any level and no default was provided.

    Note:
        The key must be a valid C-style identifier (letters, numbers, underscores,
        starting with a letter or underscore). Hyphens are not allowed due to
        the underlying GlobalSettings validation.
    """
    # First check user preference
    user_pref = await get_user_preference(session, user_id, key)
    if user_pref is not None:
        return user_pref

    # Fall back to site-wide setting
    try:
        site_setting = await get_setting(session, key)
        if site_setting is not None:
            return site_setting
    except (SettingsError, PermissionError):
        # Setting doesn't exist or user doesn't have permission to read
        # site-wide settings - fall through to default
        pass

    return default


async def password_check(session: AsyncSession, passwd: str):
    """
    Check password for validity and throw an error if invalid
    based on global flags and settings.
    """
    password_min_length_enabled = await get_password_min_length_enabled(session)
    password_max_length_enabled = await get_password_max_length_enabled(session)
    password_digit_enabled = await get_password_digit_enabled(session)
    password_upper_enabled = await get_password_upper_enabled(session)
    password_lower_enabled = await get_password_lower_enabled(session)
    password_special_symbols_enabled = await get_password_special_symbols_enabled(
        session
    )

    special_sym = await get_password_special_symbols(session)
    min_length = await get_password_min_length(session)
    max_length = await get_password_max_length(session)

    if len(special_sym) == 0:
        password_special_symbols_enabled = False

    if password_min_length_enabled and len(passwd) < min_length:
        raise PasswordError(
            ErrorCode.PasswordTooShort,
            "length should be at least {}".format(min_length),
        )
    if password_max_length_enabled and len(passwd) > max_length:
        raise PasswordError(
            ErrorCode.PasswordTooLong,
            "length should be not be greater than {}".format(max_length),
        )

    # Check if password contains at least one digit, uppercase letter,
    # lowercase letter, and special symbol.
    has_digit = False
    has_upper = False
    has_lower = False
    has_sym = False
    for char in passwd:
        if ord(char) >= 48 and ord(char) <= 57:
            has_digit = True
        elif ord(char) >= 65 and ord(char) <= 90:
            has_upper = True
        elif ord(char) >= 97 and ord(char) <= 122:
            has_lower = True
        elif char in special_sym:
            has_sym = True

    if password_digit_enabled and not has_digit:
        raise PasswordError(
            ErrorCode.PasswordMissingDigit, "Password should have at least one numeral"
        )
    if password_upper_enabled and not has_upper:
        raise PasswordError(
            ErrorCode.PasswordMissingUpper,
            "Password should have at least one uppercase letter",
        )
    if password_lower_enabled and not has_lower:
        raise PasswordError(
            ErrorCode.PasswordMissingLower,
            "Password should have at least one lowercase letter",
        )
    if password_special_symbols_enabled and not has_sym:
        raise PasswordError(
            ErrorCode.PasswordMissingSymbol,
            "Password should have at least one of the symbols {}".format(special_sym),
        )


def sign_jwt(
    jwt_secret: str,
    jwt_algorithm: str,
    user_id: int,
    expires: Optional[timedelta] = timedelta(hours=2),
    cur_time: Optional[datetime] = None,
) -> Dict[str, Any]:
    if cur_time is None:
        cur_time = datetime.now(timezone.utc)
    expire_time = cur_time + expires
    payload = {
        "user_id": user_id,
        "expires": time.mktime(expire_time.timetuple()),
        "uuid": str(uuid.uuid4()),
    }
    token = jwt.encode(payload, jwt_secret, algorithm=jwt_algorithm)
    payload.update({"token": token})
    return payload


def decode_jwt(jwt_secret: str, jwt_algorithm: str, token: str) -> Dict[str, str]:
    try:
        ret = jwt.decode(token, jwt_secret, algorithms=[jwt_algorithm])
    except InvalidSignatureError:
        raise AuthorizedSessionError(
            ErrorCode.InvalidTokenSignature, "Invalid token signature"
        )
    except jwt.PyJWTError:
        # Malformed, expired, or otherwise undecodable tokens (e.g. an empty
        # or non-JWT string such as "null") must surface as a clean 401 via
        # AuthorizedSessionError rather than escaping as an uncaught
        # exception (which the JWTBearer dependency would turn into a 500).
        raise AuthorizedSessionError(ErrorCode.InvalidTokenSignature, "Invalid token")

    return ret


async def authorized_session_launch(
    session: AsyncSession,
    user_id: int,
    jwt_secret: str,
    jwt_algorithm: str,
    request: Optional[Any] = None,
    expire_delta: Optional[timedelta] = None,
    cur_time: Optional[datetime] = None,
    oidc_client_id: Optional[str] = None,
    oidc_client_name: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Use this to generate an authorized session record
    for the specified user. It returns the token payload
    with the token itself included in the payload dict.

    ``oidc_client_id``/``oidc_client_name`` record the application a session
    was minted for when it came from exchanging an OIDC access token (see
    :func:`execute_oidc_login`), so the sessions screen can name it and
    revoking that application's grant can sign it out.
    """
    if expire_delta is None:
        expire_delta = timedelta(hours=1)
    if cur_time is None:
        cur_time = datetime.now(timezone.utc)
    expires = cur_time + expire_delta

    statement = select(User).where(User.id == user_id)
    results = await session.exec(statement)
    user = None
    try:
        user = results.one()
    except NoResultFound:
        raise AuthorizedSessionError(
            ErrorCode.InvalidUser, "Invalid user id {}".format(user_id)
        )

    if not user.enabled:
        raise AuthorizedSessionError(
            ErrorCode.DisabledUser, "Disabled user {}".format(user_id)
        )

    session_payload = sign_jwt(
        jwt_secret, jwt_algorithm, user.id, expire_delta, cur_time
    )
    session_uuid = session_payload["uuid"]
    # Use stable hash function (sha256)
    secret_hash = sha256(jwt_secret.encode()).hexdigest()

    # Build session data with geolocation
    ip_addr = remote_addr(request) if request else None
    session_data = {
        "user_id": user.id,
        "uuid": session_uuid,
        "hashed_secret": secret_hash,
        "created_time": cur_time,
        "expires_time": expires,
        "referrer": request.referrer if request else None,
        "user_agent": str(request.user_agent) if request else None,
        "remote_addr": ip_addr,
        "endpoint": request.endpoint if request else None,
        "oidc_client_id": oidc_client_id,
        "oidc_client_name": oidc_client_name,
    }

    # Add geolocation data if available
    if ip_addr:
        try:
            from .geo import lookup_ip

            geo = lookup_ip(ip_addr)
            if geo:
                session_data.update(
                    {
                        "geo_country_code": geo.country_code,
                        "geo_country_name": geo.country_name,
                        "geo_region": geo.region,
                        "geo_city": geo.city,
                    }
                )
        except Exception:
            # GeoIP lookup failed - continue without geo data
            pass

    new_as = AuthorizedSession(**session_data)
    session.add(new_as)
    await session.commit()

    await log_system_change(
        session,
        SystemLogEventCode.LaunchSession,
        "launching session {}".format(session_uuid),
        request,
        cur_time,
        user.id,
    )

    return session_payload


async def authorized_sessions(
    session: AsyncSession,
    user_id: Optional[int] = None,
    verified_only: Optional[bool] = False,
    jwt_secret: Optional[str] = None,
) -> List[AuthorizedSession]:
    """
    Returns all authorized sessions that match the user_id.
    """
    statement = select(AuthorizedSession)
    if user_id is not None:
        statement = statement.where(AuthorizedSession.user_id == user_id)
    statement = statement.order_by(AuthorizedSession.created_time.desc())
    result = await session.exec(statement)
    sessions = result.all()
    if not verified_only:
        return sessions
    if jwt_secret is None:
        raise AuthorizedSessionError(
            ErrorCode.InvalidSecret,
            "Null secret when trying to return verified authorized sessions",
        )
    verified_sessions = []
    for auth_session in sessions:
        try:
            await authorized_session_verify(session, auth_session.uuid, jwt_secret)
            verified_sessions.append(auth_session)
        except TXWTFError as e:
            pass
    return verified_sessions


async def authorized_session_verify(
    session: AsyncSession, session_uuid: str, jwt_secret: str
):
    """
    Raises an exception if there is a problem with the
    session or if it has been deactivated. Returns the session's user.
    """
    logger.debug(f"Verifying session {session_uuid}")
    statement = select(AuthorizedSession).where(AuthorizedSession.uuid == session_uuid)
    results = await session.exec(statement)

    # get the session
    auth_sess = None
    try:
        auth_sess = results.one()
        logger.debug(
            f"Found session: user_id={auth_sess.user_id}, expires={auth_sess.expires_time}, active={auth_sess.active}"
        )
    except NoResultFound:
        logger.warning(f"Session {session_uuid} not found in database")
        raise AuthorizedSessionError(
            ErrorCode.UknownSession, "Cannot find session {}".format(session_uuid)
        )

    statement = select(User).where(User.id == auth_sess.user_id)
    user = (await session.exec(statement)).one_or_none()

    # Use stable hash function (sha256)
    secret_hash = sha256(jwt_secret.encode()).hexdigest()
    error = _authorized_session_refusal(
        auth_sess, user, secret_hash, datetime.now(timezone.utc)
    )
    if error is not None:
        if error._code in (ErrorCode.InvalidSession, ErrorCode.ExpiredSession):
            logger.warning("Session %s refused: %s", session_uuid, error._msg)
        raise error
    return user


def _authorized_session_refusal(
    auth_sess: AuthorizedSession,
    user: Optional[User],
    secret_hash: str,
    now: datetime,
) -> Optional[AuthorizedSessionError]:
    """Why a loaded session may not be used, or None if it may.

    Shared by :func:`authorized_session_verify` (one session, raising) and
    :func:`authorized_sessions_live` (many, batched) so the two cannot
    drift. The checks run in this order, and the first failure wins.
    """
    # check if this session matches the secret
    if secret_hash != auth_sess.hashed_secret:
        return AuthorizedSessionError(ErrorCode.InvalidSession, "Secret mismatch")

    # check if it is expired
    # Handle offset-naive datetimes from databases like SQLite
    expires_time = auth_sess.expires_time
    if expires_time.tzinfo is None:
        expires_time = expires_time.replace(tzinfo=timezone.utc)
    if expires_time <= now:
        return AuthorizedSessionError(
            ErrorCode.ExpiredSession,
            "Session {} is expired since {}".format(
                auth_sess.uuid, auth_sess.expires_time
            ),
        )

    # check if the account still exists and is still enabled
    if user is None:
        return AuthorizedSessionError(
            ErrorCode.InvalidUser, "Invalid user id {}".format(auth_sess.user_id)
        )
    if not user.enabled:
        return AuthorizedSessionError(
            ErrorCode.DisabledUser,
            "Disabled user {}({})".format(user.username, user.id),
        )

    # check if the session was deactivated.
    if not auth_sess.active:
        return AuthorizedSessionError(
            ErrorCode.DeactivatedSession,
            "Deactivated session {}".format(auth_sess.uuid),
        )
    return None


# Session uuids per query in authorized_sessions_live, which keeps the IN list
# well under SQLite's bound-parameter limit.
_SESSIONS_LIVE_BATCH = 500


async def authorized_sessions_live(
    session: AsyncSession,
    session_uuids: Iterable[str],
    jwt_secret: str,
    cur_time: Optional[datetime] = None,
) -> Set[str]:
    """
    The subset of ``session_uuids`` that :func:`authorized_session_verify`
    would accept: known, signed with ``jwt_secret``, unexpired, not
    deactivated, and belonging to an enabled user.

    One query per 500 sessions, for re-checking many sessions at once (the
    sessions behind a process's open WebSockets) without a query each.
    """
    secret_hash = sha256(jwt_secret.encode()).hexdigest()
    now = cur_time if cur_time is not None else datetime.now(timezone.utc)
    pending = sorted(set(session_uuids))
    live: Set[str] = set()
    for start in range(0, len(pending), _SESSIONS_LIVE_BATCH):
        batch = pending[start : start + _SESSIONS_LIVE_BATCH]
        statement = (
            select(AuthorizedSession, User)
            .join(User, User.id == AuthorizedSession.user_id, isouter=True)
            .where(col(AuthorizedSession.uuid).in_(batch))
        )
        for auth_sess, user in (await session.exec(statement)).all():
            if _authorized_session_refusal(auth_sess, user, secret_hash, now) is None:
                live.add(auth_sess.uuid)
    return live


async def authorized_session_deactivate(
    session: AsyncSession,
    session_uuid: str,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
):
    """
    Set the session as deactivated. Future commands with the session token
    should have an authorization error.

    Permission levels:
    - Own session: No permission required
    - Session of user in a group where current user is admin: AuthorizedSessionDeactivateGroup
    - Any session: AuthorizedSessionDeactivateAny
    """
    statement = select(AuthorizedSession).where(AuthorizedSession.uuid == session_uuid)
    results = await session.exec(statement)
    auth_sess = None
    try:
        auth_sess = results.one()
    except NoResultFound:
        raise AuthorizedSessionError(
            ErrorCode.UknownSession, "Cannot find session {}".format(session_uuid)
        )

    if auth_sess.user_id != session.__user_id:
        # Not own session - check for group admin or full admin permission
        if await _is_user_group_admin_of(session, session.__user_id, auth_sess.user_id):
            await authorize_database_session(
                session, PermissionCode.AuthorizedSessionDeactivateGroup
            )
        else:
            await authorize_database_session(
                session, PermissionCode.AuthorizedSessionDeactivateAny
            )

    auth_sess.active = False
    session.add(auth_sess)
    await session.commit()

    # Open WebSockets on this session, on any worker, close promptly.
    await emit_sessions_revoked([session_uuid])

    if cur_time is None:
        cur_time = datetime.now(timezone.utc)

    await log_system_change(
        session,
        SystemLogEventCode.DeactivateSession,
        "deactivating session {}".format(session_uuid),
        request,
        cur_time,
        auth_sess.user_id,
    )


async def get_email_validate_deliverability_enabled(
    session: AsyncSession,
    default: Optional[Any] = EMAIL_VALIDATE_DELIVERABILITY_ENABLED,
):
    return int(
        await get_setting(session, "email_validate_deliv_enabled", default=default)
    )


async def generate_email_verification_code(
    session: AsyncSession,
    user_id: int,
    request: Optional[Any] = None,
    require_delivery: bool = False,
) -> str:
    """
    Generate and store an email verification code for a user, then try to
    email it. Returns the generated (plaintext) code.

    The code is always generated and stored BEFORE delivery is attempted, so a
    delivery problem never leaves the user without a pending code. Delivery is
    only attempted when email is configured and enabled on this server, and
    the outcome is recorded honestly in the system log: EmailVerificationSent
    when the send succeeded, EmailVerificationSendFailed otherwise.

    With ``require_delivery=True`` an ``EmailError`` is raised (after the code
    has been stored and logged) when the code could not be emailed:

    - ``ErrorCode.EmailNotEnabled`` -- SMTP is not configured, or email
      sending is disabled, so delivery was never attempted
    - ``ErrorCode.EmailSendFailed`` -- the send was attempted and failed

    Callers for which delivery is best-effort (registration) leave it False
    and simply get the code back.
    """
    import secrets
    from txwtf.core.email import get_email_config_from_settings, send_verification_email
    from txwtf.core.errors import EmailError

    statement = select(User).where(User.id == user_id)
    results = await session.exec(statement)
    try:
        user = results.one()
    except NoResultFound:
        raise UserError(ErrorCode.UserDoesNotExist, "User not found")

    # Generate a 6-digit code
    code = str(secrets.randbelow(900000) + 100000)

    # SECURITY: never persist the plaintext code. Store only a keyed/salted
    # hash sized to fit the legacy 32-char column (8-hex salt + '$' + 23-hex
    # truncated HMAC digest). The plaintext ``code`` is returned to the caller
    # so it can be emailed, but it is not written to the database.
    user.email_verification_code = _hash_verification_code(
        code, salt_bytes=4, digest_len=23
    )
    user.email_verification_code_expires = datetime.now(timezone.utc) + timedelta(
        hours=24
    )
    user.email_verification_attempts = 0
    session.add(user)
    await session.commit()
    await session.refresh(user)

    # Try to send the verification email. Work out WHY delivery could not
    # happen (or that it failed) so the system log and the caller see the
    # truth rather than an unconditional "sent".
    #
    # failure = (error code, short reason for the log, message for the caller)
    email_config = await get_email_config_from_settings(session)
    failure = None
    if not email_config.smtp_configured:
        failure = (
            ErrorCode.EmailNotEnabled,
            "SMTP is not configured",
            "Email is not configured on this server, so the verification "
            "code could not be sent. Ask an administrator to set up SMTP.",
        )
    elif not email_config.email_enabled:
        failure = (
            ErrorCode.EmailNotEnabled,
            "email sending is disabled",
            "Email sending is disabled on this server, so the verification "
            "code could not be sent. Ask an administrator to enable email.",
        )
    else:
        # site_title is a server-level setting that may have been stamped
        # with an admin user_id; bypass ownership check so non-admin
        # users (or freshly-registered users) can still resolve it.
        site_name = (
            await get_setting(
                session, "site_title", default="tx.wtf", check_ownership=False
            )
            or "tx.wtf"
        )
        try:
            sent = await send_verification_email(
                email_config,
                user.email,
                user.username,
                code,
                site_name=site_name,
            )
        except Exception as e:
            # send_email() already converts SMTP errors into a False return;
            # this catches anything else so a crash can never masquerade as
            # a delivered code.
            logger.error(f"Verification email to {user.email} raised: {e}")
            sent = False
        if not sent:
            failure = (
                ErrorCode.EmailSendFailed,
                "the SMTP send failed",
                "The verification email could not be sent. Try again later "
                "or contact an administrator.",
            )

    if failure is None:
        await log_system_change(
            session,
            SystemLogEventCode.EmailVerificationSent,
            f"Email verification code sent to {user.email}",
            request,
            user_id=user_id,
        )
        return code

    error_code, reason, message = failure
    logger.warning(
        f"Email verification code for {user.email} was stored but not sent: "
        f"{reason}"
    )
    await log_system_change(
        session,
        SystemLogEventCode.EmailVerificationSendFailed,
        f"Email verification code not sent to {user.email}: {reason}",
        request,
        user_id=user_id,
    )
    if require_delivery:
        raise EmailError(error_code, message)
    return code


def _burn_email_verification_code(user: User) -> None:
    """Clear a user's pending email-verification code and its attempt count."""
    user.email_verification_code = None
    user.email_verification_code_expires = None
    user.email_verification_attempts = 0


async def verify_email_code(
    session: AsyncSession,
    user_id: int,
    code: str,
    request: Optional[Any] = None,
) -> bool:
    """
    Verify an email verification code for a user.
    Returns True if verification was successful.
    """
    statement = select(User).where(User.id == user_id)
    results = await session.exec(statement)
    try:
        user = results.one()
    except NoResultFound:
        raise UserError(ErrorCode.UserDoesNotExist, "User not found")

    if not user.email_verification_code:
        raise UserError(ErrorCode.InvalidInput, "No verification code pending")

    if user.email_verification_code_expires:
        expires = user.email_verification_code_expires
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) > expires:
            raise UserError(ErrorCode.InvalidInput, "Verification code has expired")

    # Already out of guesses (the code is burned on the failure that reaches
    # the cap, so this only catches a row left over from before the cap).
    if (user.email_verification_attempts or 0) >= EMAIL_VERIFY_MAX_ATTEMPTS:
        _burn_email_verification_code(user)
        session.add(user)
        await session.commit()
        raise UserError(ErrorCode.InvalidInput, "Invalid verification code")

    # SECURITY: the stored value is a keyed/salted hash (see
    # generate_email_verification_code), so compare in constant time. Every
    # wrong guess counts against this code, and the code is burned once
    # EMAIL_VERIFY_MAX_ATTEMPTS is reached, as confirm_password_reset does.
    if not _verify_verification_code(code or "", user.email_verification_code):
        user.email_verification_attempts = (user.email_verification_attempts or 0) + 1
        if user.email_verification_attempts >= EMAIL_VERIFY_MAX_ATTEMPTS:
            _burn_email_verification_code(user)
        session.add(user)
        await session.commit()
        raise UserError(ErrorCode.InvalidInput, "Invalid verification code")

    user.email_verified = True
    _burn_email_verification_code(user)
    session.add(user)
    await session.commit()
    await session.refresh(user)

    await log_system_change(
        session,
        SystemLogEventCode.EmailVerified,
        f"Email verified for user {user.username}",
        request,
        user_id=user_id,
    )

    return True


async def log_system_change(
    session: AsyncSession,
    event_code: int,
    event_desc: str,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
    user_id: Optional[int] = None,
) -> None:
    if cur_time is None:
        now = datetime.now(timezone.utc)
    else:
        now = cur_time

    # Coerce IntEnum members (e.g. SystemLogEventCode.X) to plain ints. On
    # Python 3.10 some DB drivers (notably pymysql) fall back to str() for
    # IntEnum subtypes, producing values like "SystemLogEventCode.GroupAddPermission"
    # which MySQL/PostgreSQL reject for the integer event_code column.
    if event_code is not None:
        event_code = int(event_code)

    log_data = defaultdict(None)
    log_data.update(
        {
            "user_id": user_id,
            "event_code": event_code,
            "event_time": now,
            "event_desc": event_desc,
        }
    )
    if request is not None:
        ip_addr = remote_addr(request)
        log_data.update(
            {
                "referrer": request.referrer,
                "user_agent": str(request.user_agent),
                "remote_addr": ip_addr,
                "endpoint": str(request.endpoint),
            }
        )
        # Add geolocation data
        try:
            from .geo import lookup_ip

            geo = lookup_ip(ip_addr)
            if geo:
                log_data.update(
                    {
                        "geo_country_code": geo.country_code,
                        "geo_country_name": geo.country_name,
                        "geo_region": geo.region,
                        "geo_city": geo.city,
                    }
                )
        except Exception:
            # GeoIP lookup failed - continue without geo data
            pass
    if hasattr(session, "__user_id"):
        log_data["auth_user_id"] = session.__user_id

    new_log = SystemLog(**log_data)
    session.add(new_log)
    await session.commit()


async def get_system_log(
    session: AsyncSession,
    user_id: Optional[int] = None,
    event_code: Optional[int] = None,
    limit: int = 50,
    offset: int = 0,
    order_desc: bool = True,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
) -> Tuple[List[SystemLog], int]:
    """
    Get system log entries with pagination support.

    If user_id is specified, returns only log entries for that user.
    If event_code is specified, filters by event code.
    start_time and end_time bound event_time (start inclusive, end exclusive);
    clients should send a window, since the log can hold millions of rows.

    Returns a tuple of (log_entries, total_count).

    Permission logic:
    - SystemLogRead: Can read all log entries
    - SystemLogReadSelf: Can only read entries where user_id matches session user
    """
    session_user_id = get_session_user(session)

    # Coerce IntEnum to int for MySQL/pymysql on Python 3.10, where an
    # IntEnum stringifies to its name and would not match the integer column.
    if event_code is not None:
        event_code = int(event_code)

    # Check permissions - try SystemLogRead first (all logs), then SystemLogReadSelf (own logs only)
    can_read_all = False
    can_read_self = False

    try:
        await authorize_database_session(session, PermissionCode.SystemLogRead)
        can_read_all = True
    except PermissionError:
        pass

    if not can_read_all:
        try:
            await authorize_database_session(session, PermissionCode.SystemLogReadSelf)
            can_read_self = True
        except PermissionError:
            pass

    if not can_read_all and not can_read_self:
        raise PermissionError(
            ErrorCode.AccessDenied, "No permission to read system log"
        )

    # If user can only read self, force user_id filter to session user
    if can_read_self and not can_read_all:
        user_id = session_user_id

    # Build the query
    statement = select(SystemLog)

    if user_id is not None:
        statement = statement.where(SystemLog.user_id == user_id)

    if event_code is not None:
        statement = statement.where(SystemLog.event_code == event_code)
    if start_time is not None:
        statement = statement.where(SystemLog.event_time >= start_time)
    if end_time is not None:
        statement = statement.where(SystemLog.event_time < end_time)

    # Get total count first (before pagination). Counted in the database: the
    # log has millions of rows, and loading them to count them exhausted the
    # backend's memory and stalled the whole site (tx.wtf, 2026-12-09).
    count_statement = select(func.count(SystemLog.id))
    if user_id is not None:
        count_statement = count_statement.where(SystemLog.user_id == user_id)
    if event_code is not None:
        count_statement = count_statement.where(SystemLog.event_code == event_code)
    if start_time is not None:
        count_statement = count_statement.where(SystemLog.event_time >= start_time)
    if end_time is not None:
        count_statement = count_statement.where(SystemLog.event_time < end_time)

    total_count = (await session.exec(count_statement)).one()

    # Apply ordering
    if order_desc:
        statement = statement.order_by(SystemLog.event_time.desc())
    else:
        statement = statement.order_by(SystemLog.event_time.asc())

    # Apply pagination
    statement = statement.offset(offset).limit(max(1, min(limit, 1000)))

    results = await session.exec(statement)
    log_entries = results.all()

    return log_entries, total_count


async def get_default_group(
    session: AsyncSession,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> Group:
    """Gets or creates the default user group with standard user permissions.

    Also ensures all expected user permissions are present (for upgrades).
    """
    default_group = await get_default_user_group(session)
    default_group_desc = await get_default_user_group_description(session)
    if not await _has_group(session, group_name=default_group):
        # Create the group directly without permission check
        group = await create_system_object(
            session,
            Group,
            name=default_group,
            desc=default_group_desc,
            creator_user_id=0,  # system created
        )
        await session.refresh(group)

        # Add default user permissions to the group
        await _add_group_permission(
            session, group.id, list(PermissionGroups.user), request, cur_time
        )

        await log_system_change(
            session,
            SystemLogEventCode.GroupCreate,
            "creating default user group {} [{}]".format(group.name, group.id),
            request,
            cur_time,
        )
    else:
        group = await get_group(session, group_name=default_group)

        # Ensure all expected user permissions are present (for upgrades)
        existing_perms = await _get_group_permissions(session, group.id)
        missing_perms = [p for p in PermissionGroups.user if p not in existing_perms]
        if missing_perms:
            await _add_group_permission(
                session, group.id, missing_perms, request, cur_time
            )
            await log_system_change(
                session,
                SystemLogEventCode.GroupAddPermission,
                "added {} missing permissions to default user group {} [{}]".format(
                    len(missing_perms), group.name, group.id
                ),
                request,
                cur_time,
            )
    return group


async def backfill_users_into_default_group(
    session: AsyncSession,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> int:
    """Add every user that has no group membership to the default user group.

    Existing users who registered before the default group existed (or
    who registered with ``add_user_to_default_group=False``) end up
    with no group memberships and therefore no user-level permissions,
    which breaks things like creating their own mailbox. This helper
    is idempotent and intended to be called at startup right after
    :func:`get_default_group`.

    Returns the number of users that were added to the default group.
    """
    default_group = await get_default_user_group(session)
    group = await get_group(session, group_name=default_group)

    # Users with no GroupAssociation rows at all. Never a guest: one an admin
    # took out of the guests group must not gain the user permissions.
    stmt = (
        select(User.id)
        .outerjoin(GroupAssociation, User.id == GroupAssociation.user_id)
        .where(GroupAssociation.id.is_(None))
        .where(User.is_guest == False)  # noqa: E712
    )
    result = await session.execute(stmt)
    user_ids = [row[0] for row in result.all()]

    added = 0
    for user_id in user_ids:
        try:
            await _add_user_to_group(
                session,
                group.id,
                user_id,
                request,
                cur_time,
                is_group_admin=False,
                do_commit=False,
            )
            added += 1
        except GroupError:
            # Already a member via a concurrent path — ignore.
            continue
    if added:
        await session.commit()
    return added


async def register_user(
    session: AsyncSession,
    username: str,
    password: str,
    verify_password: str,
    name: str,
    email: EmailStr,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
    add_user_to_default_group=False,
    invite_code: Optional[str] = None,
) -> User:
    """
    Perform user registration.

    Args:
        session: Database session
        username: Unique username
        password: User password
        verify_password: Password confirmation
        name: Display name
        email: Email address
        request: Optional HTTP request for logging
        cur_time: Optional current timestamp
        add_user_to_default_group: Add user to default group
        invite_code: Optional invite code (required if invite-only mode is enabled)
    """
    from txwtf.core.invites import (
        is_invite_only_mode,
        validate_invite_code,
        use_invite_code,
    )

    # Check if invite code is required
    invite_only = await is_invite_only_mode(session)
    if invite_only:
        if not invite_code:
            raise RegistrationError(
                ErrorCode.InviteRequired, "Registration requires an invite code"
            )
        # Validate invite code
        is_valid, error = await validate_invite_code(session, invite_code)
        if not is_valid:
            raise RegistrationError(ErrorCode.InvalidInviteCode, error)
    elif invite_code:
        # Invite code is optional but provided - validate it
        is_valid, error = await validate_invite_code(session, invite_code)
        if not is_valid:
            raise RegistrationError(ErrorCode.InvalidInviteCode, error)

    if password != verify_password:
        raise RegistrationError(ErrorCode.PasswordMismatch, "Password mismatch!")

    # make sure the password passes system checks
    await password_check(session, password)

    # if this returns a user, then the email already exists in database
    statement = select(User).where(User.email == email)
    results = await session.exec(statement)
    user = None
    try:
        user = results.one()
    except NoResultFound:
        pass

    # if a user is found by email, throw an error
    if user is not None:
        raise RegistrationError(ErrorCode.EmailExists, "Email address already exists")

    # if the username is an invalid identifier, bail
    if not valid_identifier(username):
        raise RegistrationError(
            ErrorCode.InvalidIdentifier, "Invalid identifier " + username
        )
    # guest-... names belong to guest accounts (txwtf.core.guests), so an
    # account can't pass for a guest or take a name a guest will need.
    if username.lower().startswith("guest-"):
        raise RegistrationError(
            ErrorCode.InvalidIdentifier, "Usernames starting guest- are reserved"
        )

    # if this returns a user, then the username already exists in database
    statement = select(User).where(User.username == username)
    results = await session.exec(statement)
    user = None
    try:
        user = results.one()
    except NoResultFound:
        pass

    if user is not None:
        raise RegistrationError(ErrorCode.UsernameExists, "Username already exists")

    # check email validity
    check_deliverability = await get_email_validate_deliverability_enabled(session)
    try:
        emailinfo = await asyncify(validate_email)(
            email, check_deliverability=check_deliverability
        )
        email = emailinfo.normalized
    except EmailNotValidError as e:
        raise RegistrationError(ErrorCode.InvalidEmail, str(e))

    if cur_time is None:
        now = datetime.now(timezone.utc)
    else:
        now = cur_time

    # create a new user with the form data. Hash the password so the
    # plaintext version isn't saved.
    new_user = await create_system_object(
        session,
        User,
        email=email,
        name=name,
        password=generate_password_hash(password),
        created_time=now,
        modified_time=now,
        avatar_url=await get_default_avatar(session),
        card_image_url=await get_default_card_image(session),
        header_image_url=await get_default_header_image(session),
        header_text=name,
        description="{} is on the scene".format(name),
        email_verified=False,
        is_admin=False,
        last_login=None,
        last_login_addr=None,
        view_count=0,
        post_view_count=0,
        username=username,
        post_count=0,
    )

    await log_system_change(
        session,
        SystemLogEventCode.UserCreate,
        "creating new user {} [{}]".format(new_user.username, new_user.id),
        request,
        now,
        new_user.id,
    )

    await session.refresh(new_user)

    # If this is the first user (id == 1), add them to the admin group as admin
    if new_user.id == 1:
        # Bootstrap: the genuine first user becomes the instance super-admin so
        # the is_admin-based admin model is actually usable (otherwise
        # set_user_admin, which requires current_user.is_admin, could never
        # promote anyone). This is set server-side, gated strictly to the true
        # first user (id == 1), and is NEVER taken from the registration
        # request body (is_admin is not a registration input).
        new_user.is_admin = True
        session.add(new_user)
        await session.commit()
        await session.refresh(new_user)
        admin_group = await get_or_create_admin_group(session, request, cur_time)
        await _add_user_to_group(
            session, admin_group.id, new_user.id, request, cur_time, is_group_admin=True
        )

    if add_user_to_default_group:
        group = await get_default_group(session, request, cur_time)
        await add_user_to_group(session, group.id, new_user.id)

    # Emit user registration event
    await emit_user_event(
        EventType.USER_REGISTERED,
        user_id=new_user.id,
        data={
            "username": new_user.username,
            "email": new_user.email,
            "name": new_user.name,
        },
    )

    # Generate email verification code and send verification email
    try:
        await generate_email_verification_code(session, new_user.id, request)
    except Exception as e:
        logger.warning(
            f"Failed to send verification email for {new_user.username}: {e}"
        )

    # Best-effort: send a welcome email greeting the user and reminding
    # them of their username. Failures must not abort registration.
    try:
        from txwtf.core.email import (
            get_email_config_from_settings,
            send_welcome_email,
        )

        email_config = await get_email_config_from_settings(session)
        if email_config.smtp_configured:
            site_name = (
                await get_setting(
                    session, "site_title", default="tx.wtf", check_ownership=False
                )
                or "tx.wtf"
            )
            site_url = (
                await get_setting(
                    session, "site_url", default="", check_ownership=False
                )
                or ""
            )
            await send_welcome_email(
                email_config,
                new_user.email,
                new_user.username,
                name=new_user.name,
                site_name=site_name,
                site_url=site_url,
            )
            await log_system_change(
                session,
                SystemLogEventCode.WelcomeEmailSent,
                f"Welcome email sent to {new_user.email}",
                request,
                user_id=new_user.id,
            )
    except Exception as e:
        logger.warning(f"Failed to send welcome email for {new_user.username}: {e}")

    # Record invite code usage if one was provided
    if invite_code:
        try:
            await use_invite_code(session, invite_code, new_user.id)
        except Exception as e:
            logger.warning(
                f"Failed to record invite code usage for {new_user.username}: {e}"
            )

    # Auto-enroll the new user in the free-tier attachment storage
    # quota contract so any subsequent UserFile uploads (avatars, post
    # attachments, mailbox exports, …) are tracked and billed once
    # they exceed the included allowance. Failure here is non-fatal —
    # users without a contract simply aren't billed for storage until
    # an admin / migration creates one.
    try:
        from txwtf.core.billing import ensure_user_attachment_contract

        await ensure_user_attachment_contract(session, new_user.id)
        # ensure_user_attachment_contract uses session.flush() but does
        # not commit; if the caller's `async with get_session(...)`
        # block exits without an explicit commit (the prevailing
        # pattern in this codebase), the contract row would be rolled
        # back even though earlier steps in register_user committed
        # the user. Commit explicitly so signup-time enrollment is
        # durable.
        await session.commit()
    except Exception as exc:
        logger.warning(
            "Failed to enroll user %s in attachment storage contract: %s",
            new_user.username,
            exc,
        )

    # Best-effort: auto-provision a default mailbox if the operator has
    # enabled it (miab/enabled=1 AND miab/auto_provision_on_register=1).
    # Failures here are intentionally swallowed — registration must
    # succeed even if Mail-in-a-Box is misconfigured or unreachable,
    # and a user is allowed to have no mailbox at all.
    try:
        from txwtf.core.mailbox_register import auto_provision_user_mailbox

        await auto_provision_user_mailbox(session, new_user)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "auto_provision_user_mailbox failed for %s: %s",
            new_user.username,
            exc,
        )

    return new_user


async def update_user(
    session: AsyncSession,
    user_id: int,
    name: Optional[str] = None,
    email: Optional[EmailStr] = None,
    password: Optional[str] = None,
    avatar_url: Optional[str] = None,
    avatar_file_id: Optional[int] = None,
    header_image_url: Optional[str] = None,
    header_image_file_id: Optional[int] = None,
    header_text: Optional[str] = None,
    card_image_url: Optional[str] = None,
    card_image_file_id: Optional[int] = None,
    profile_bg_url: Optional[str] = None,
    profile_bg_file_id: Optional[int] = None,
    description: Optional[str] = None,
    enabled: Optional[bool] = None,
    timezone: Optional[str] = None,
    timezone_source: Optional[str] = None,
    storage_limit: Optional[int] = None,
    notification_email_enabled: Optional[bool] = None,
    login_2fa_email_enabled: Optional[bool] = None,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> User:
    """
    Update a user's profile information.

    Permission logic:
    - UserWrite: Can update any user (admin)
    - UserWriteSelf: Can update own profile (but not password or enabled status)
    - UserWriteAsGroup: Can update users in shared groups

    Args:
        session: Database session
        user_id: ID of the user to update
        name: New name (optional)
        email: New email (optional). Changing it resets ``email_verified``
            and, because the emailed sign-in code is only ever enforced
            against a verified address, also turns ``login_2fa_email_enabled``
            OFF (logged); the owner re-enables it once the new address is
            verified.
        password: New password (optional) - requires UserWrite permission
        avatar_url: New avatar URL (optional) - legacy, use avatar_file_id
        avatar_file_id: UserFile ID for avatar (optional)
        header_image_url: New header image URL (optional) - legacy, use header_image_file_id
        header_image_file_id: UserFile ID for header image (optional)
        header_text: New header text (optional)
        card_image_url: New card image URL (optional) - legacy, use card_image_file_id
        card_image_file_id: UserFile ID for card image (optional)
        description: New description (optional)
        enabled: Enable/disable user (optional) - requires UserWrite permission
        login_2fa_email_enabled: Require an emailed code at login (optional).
            Only the account owner can turn it ON, and only with a verified
            email; the owner or a UserWrite admin can turn it OFF.
        request: Optional request object for logging
        cur_time: Optional current time for logging

    Returns:
        Updated User object
    """
    # Check permissions
    can_write_all = False
    can_write_self = False
    can_write_group = False
    session_user_id = get_session_user(session)

    try:
        await authorize_database_session(session, PermissionCode.UserWrite)
        can_write_all = True
    except PermissionError:
        pass

    if not can_write_all:
        try:
            await authorize_database_session(session, PermissionCode.UserWriteSelf)
            can_write_self = True
        except PermissionError:
            pass

    if not can_write_all and not can_write_self:
        try:
            await authorize_database_session(session, PermissionCode.UserWriteAsGroup)
            can_write_group = True
        except PermissionError:
            pass

    if not can_write_all and not can_write_self and not can_write_group:
        raise PermissionError(ErrorCode.AccessDenied, "No permission to update users")

    # Self-write only works for own profile
    if can_write_self and not can_write_all and not can_write_group:
        if user_id != session_user_id:
            raise PermissionError(ErrorCode.AccessDenied, "Can only update own profile")

    # Group write requires being a group admin of a group the target belongs to
    if can_write_group and not can_write_all:
        if user_id != session_user_id:
            if not await _is_user_group_admin_of(session, session_user_id, user_id):
                raise PermissionError(
                    ErrorCode.AccessDenied,
                    "You must be a group admin of a group this user belongs to",
                )

    # Password, enabled status, and storage_limit require full UserWrite permission
    if (
        password is not None or enabled is not None or storage_limit is not None
    ) and not can_write_all:
        raise PermissionError(
            ErrorCode.AccessDenied,
            "Only admins can change password, enabled status, or storage limit",
        )

    # Get the user
    statement = select(User).where(User.id == user_id)
    results = await session.exec(statement)
    try:
        user = results.one()
    except NoResultFound:
        raise UserError(
            ErrorCode.UserDoesNotExist, "User {} does not exist".format(user_id)
        )

    if cur_time is None:
        from datetime import timezone as dt_timezone

        cur_time = datetime.now(dt_timezone.utc)

    changes = []

    # Update fields if provided
    if name is not None and name != user.name:
        user.name = name
        changes.append("name")

    if email is not None and email != user.email:
        # Validate email
        check_deliverability = await get_email_validate_deliverability_enabled(session)
        try:
            emailinfo = await asyncify(validate_email)(
                email, check_deliverability=check_deliverability
            )
            email = emailinfo.normalized
        except EmailNotValidError as e:
            raise UserError(ErrorCode.InvalidEmail, str(e))

        # Check if email already exists
        stmt = select(User).where(User.email == email).where(User.id != user_id)
        existing = await session.exec(stmt)
        try:
            existing.one()
            raise UserError(ErrorCode.EmailExists, "Email address already exists")
        except NoResultFound:
            pass

        user.email = email
        user.email_verified = False  # Reset verification on email change
        changes.append("email")
        if user.login_2fa_email_enabled:
            # execute_login only honours the second factor while the address
            # is verified (an unverified one cannot receive the code), so
            # leaving the flag set here would make the account silently fall
            # back to password-only login while Settings still shows the
            # code as required. Turn it off explicitly and say so in the log;
            # the owner can turn it back on once the new address is verified.
            user.login_2fa_email_enabled = False
            changes.append("login_2fa_email_enabled=false (email changed)")

    if password is not None:
        await password_check(session, password)
        user.password = generate_password_hash(password)
        changes.append("password")

    if avatar_url is not None and avatar_url != user.avatar_url:
        user.avatar_url = avatar_url
        changes.append("avatar_url")

    if avatar_file_id is not None and avatar_file_id != user.avatar_file_id:
        # Verify the file exists and belongs to the user
        from txwtf.core.model import UserFile

        stmt = select(UserFile).where(
            UserFile.id == avatar_file_id,
            UserFile.user_id == user_id,
            UserFile.deleted == False,
        )
        result = await session.exec(stmt)
        user_file = result.first()
        if user_file is None:
            raise UserError(
                ErrorCode.InvalidInput,
                "Avatar file not found or does not belong to this user",
            )
        user.avatar_file_id = avatar_file_id
        # Clear legacy avatar_url when using file-based avatar
        user.avatar_url = None
        changes.append("avatar_file_id")

    if header_image_url is not None and header_image_url != user.header_image_url:
        user.header_image_url = header_image_url
        changes.append("header_image_url")

    if (
        header_image_file_id is not None
        and header_image_file_id != user.header_image_file_id
    ):
        # Verify the file exists and is accessible to the user (own file or global)
        from txwtf.core.model import UserFile

        stmt = select(UserFile).where(
            UserFile.id == header_image_file_id,
            UserFile.deleted == False,
            or_(
                UserFile.user_id == user_id,
                UserFile.is_global == True,
            ),
        )
        result = await session.exec(stmt)
        user_file = result.first()
        if user_file is None:
            raise UserError(
                ErrorCode.InvalidInput, "Header image file not found or not accessible"
            )
        user.header_image_file_id = header_image_file_id
        # Clear legacy header_image_url when using file-based image
        user.header_image_url = None
        changes.append("header_image_file_id")

    if header_text is not None and header_text != user.header_text:
        user.header_text = header_text
        changes.append("header_text")

    if card_image_url is not None and card_image_url != user.card_image_url:
        user.card_image_url = card_image_url
        changes.append("card_image_url")

    if card_image_file_id is not None and card_image_file_id != user.card_image_file_id:
        # Verify the file exists and is accessible to the user (own file or global)
        from txwtf.core.model import UserFile

        stmt = select(UserFile).where(
            UserFile.id == card_image_file_id,
            UserFile.deleted == False,
            or_(
                UserFile.user_id == user_id,
                UserFile.is_global == True,
            ),
        )
        result = await session.exec(stmt)
        user_file = result.first()
        if user_file is None:
            raise UserError(
                ErrorCode.InvalidInput, "Card image file not found or not accessible"
            )
        user.card_image_file_id = card_image_file_id
        # Clear legacy card_image_url when using file-based image
        user.card_image_url = None
        changes.append("card_image_file_id")

    if profile_bg_url is not None and profile_bg_url != user.profile_bg_url:
        user.profile_bg_url = profile_bg_url
        changes.append("profile_bg_url")

    if profile_bg_file_id is not None and profile_bg_file_id != user.profile_bg_file_id:
        # Verify the file exists and is accessible to the user (own file or global)
        from txwtf.core.model import UserFile

        stmt = select(UserFile).where(
            UserFile.id == profile_bg_file_id,
            UserFile.deleted == False,
            or_(
                UserFile.user_id == user_id,
                UserFile.is_global == True,
            ),
        )
        result = await session.exec(stmt)
        user_file = result.first()
        if user_file is None:
            raise UserError(
                ErrorCode.InvalidInput,
                "Profile background file not found or not accessible",
            )
        user.profile_bg_file_id = profile_bg_file_id
        # Clear legacy profile_bg_url when using file-based image
        user.profile_bg_url = None
        changes.append("profile_bg_file_id")

    if description is not None:
        # Profile descriptions are Quill HTML that the SPA injects with
        # innerHTML (profile page, profile cards). Run them through the same
        # allow-list sanitizer as post content so a stored <script> or
        # onerror= payload can never reach another user's browser. This also
        # rewrites Quill's <ol><li data-list="bullet"> markup into a real <ul>.
        from txwtf.core.social import sanitize_html

        description = sanitize_html(description)

    if description is not None and description != user.description:
        user.description = description
        changes.append("description")

    if timezone is not None and timezone != user.timezone:
        user.timezone = timezone
        changes.append("timezone")

    if timezone_source is not None and timezone_source in ("geoip", "browser"):
        if timezone_source != user.timezone_source:
            user.timezone_source = timezone_source
            changes.append("timezone_source")

    if enabled is not None and enabled != user.enabled:
        user.enabled = enabled
        changes.append("enabled")

    if storage_limit is not None and storage_limit != user.storage_limit:
        user.storage_limit = storage_limit
        changes.append("storage_limit")

    if (
        notification_email_enabled is not None
        and notification_email_enabled != user.notification_email_enabled
    ):
        user.notification_email_enabled = notification_email_enabled
        changes.append("notification_email_enabled")

    if login_2fa_email_enabled is not None and login_2fa_email_enabled != bool(
        user.login_2fa_email_enabled
    ):
        if login_2fa_email_enabled:
            # Turning the second factor ON is the owner's decision alone: an
            # admin (or group admin) enabling it for someone else would lock
            # that person out of an account they never chose to protect this
            # way. Turning it OFF is a recovery action, so admins may do it.
            if user_id != session_user_id:
                raise PermissionError(
                    ErrorCode.AccessDenied,
                    "Only the account owner can enable the email sign-in code",
                )
            if not user.email_verified:
                raise UserError(
                    ErrorCode.InvalidInput,
                    "Verify your email address before enabling the email "
                    "sign-in code",
                )
        elif user_id != session_user_id and not can_write_all:
            raise PermissionError(
                ErrorCode.AccessDenied,
                "Only the account owner or an admin can disable the email "
                "sign-in code",
            )
        user.login_2fa_email_enabled = login_2fa_email_enabled
        changes.append("login_2fa_email_enabled")

    user.modified_time = cur_time
    session.add(user)
    await session.commit()
    await session.refresh(user)

    if changes:
        await log_system_change(
            session,
            SystemLogEventCode.UserUpdate,
            "updated user {} [{}]: {}".format(
                user.username, user.id, ", ".join(changes)
            ),
            request,
            cur_time,
            user.id,
        )

    return user


# ==================== User Status Management ====================


async def get_away_timeout_minutes(session: AsyncSession) -> int:
    """Get the configured away timeout in minutes."""
    timeout = await get_setting(
        session, "user_away_timeout", default=USER_AWAY_TIMEOUT_MINUTES
    )
    if timeout is not None:
        try:
            return int(timeout)
        except (ValueError, TypeError):
            pass
    return USER_AWAY_TIMEOUT_MINUTES


async def get_activity_excluded_endpoints(session: AsyncSession) -> list:
    """Get the list of endpoints excluded from activity tracking."""
    endpoints = await get_setting(
        session, "activity_excluded_endpoints", default=ACTIVITY_EXCLUDED_ENDPOINTS
    )
    if endpoints:
        return [e.strip() for e in endpoints.split(",") if e.strip()]
    return [e.strip() for e in ACTIVITY_EXCLUDED_ENDPOINTS.split(",") if e.strip()]


async def has_active_sessions(session: AsyncSession, user_id: int) -> bool:
    """Check if the user has any active, non-expired sessions."""
    now = datetime.now(timezone.utc)
    statement = select(AuthorizedSession).where(
        AuthorizedSession.user_id == user_id,
        AuthorizedSession.active == True,
        AuthorizedSession.expires_time > now,
    )
    results = await session.exec(statement)
    return results.first() is not None


async def compute_user_status(
    session: AsyncSession,
    user: User,
    cur_time: Optional[datetime] = None,
) -> str:
    """
    Compute the actual status of a user based on sessions and activity.

    Returns the internal status (what the system sees), not the public status.
    For public status, use get_public_user_status().

    Status logic:
    - If manual_status is BUSY, DND, AWAY, or OFFLINE: return that.
    - If manual_status is INVISIBLE: continue computing the real status
      (which the public view will mask to OFFLINE).
    - If no active sessions: OFFLINE.
    - If last_activity is older than away timeout: AWAY.
    - Otherwise: ONLINE.
    """
    if cur_time is None:
        cur_time = datetime.now(timezone.utc)
    elif cur_time.tzinfo is None:
        # Make cur_time timezone-aware if it's naive
        cur_time = cur_time.replace(tzinfo=timezone.utc)

    # Check for manual status override
    if user.manual_status:
        if user.manual_status in (
            UserStatus.BUSY.value,
            UserStatus.DND.value,
            UserStatus.AWAY.value,
            UserStatus.OFFLINE.value,
        ):
            return user.manual_status
        # INVISIBLE users are internally ONLINE (or AWAY) but appear OFFLINE to others
        # We still compute their actual activity status

    # Check if user has active sessions
    if not await has_active_sessions(session, user.id):
        return UserStatus.OFFLINE.value

    # In a call, with the in_call setting "busy": busy while it lasts, unless
    # the user set invisible or dnd (CALLS_AND_GUESTS.md section 3).
    try:
        from txwtf.core.call_presence import shows_busy

        if await shows_busy(session, user):
            return UserStatus.BUSY.value
    except Exception:
        logger.exception("Could not check call presence for user %s", user.id)

    # Check for AWAY based on last activity
    away_timeout = await get_away_timeout_minutes(session)
    if user.last_activity:
        # Make sure we're comparing timezone-aware datetimes
        last_activity = user.last_activity
        if last_activity.tzinfo is None:
            last_activity = last_activity.replace(tzinfo=timezone.utc)

        inactivity_minutes = (cur_time - last_activity).total_seconds() / 60
        if inactivity_minutes > away_timeout:
            return UserStatus.AWAY.value
    else:
        # No recorded activity, consider them AWAY if they have sessions
        return UserStatus.AWAY.value

    return UserStatus.ONLINE.value


def get_public_user_status(user: User) -> str:
    """
    Get the public-facing status of a user.

    If the user is INVISIBLE, return OFFLINE instead of their actual status.
    """
    if user.manual_status == UserStatus.INVISIBLE.value:
        return UserStatus.OFFLINE.value
    return user.status or UserStatus.OFFLINE.value


async def update_user_status(
    session: AsyncSession,
    user: User,
    cur_time: Optional[datetime] = None,
    emit_event: bool = True,
) -> Optional[str]:
    """
    Recompute and update a user's status in the database.

    Returns the new status if it changed, None otherwise.
    """
    if cur_time is None:
        cur_time = datetime.now(timezone.utc)

    old_status = user.status
    new_status = await compute_user_status(session, user, cur_time)

    if new_status != old_status:
        user.status = new_status
        session.add(user)
        await session.commit()
        await session.refresh(user)

        if emit_event:
            from txwtf.core.events import emit_user_status_event

            # Get subscribers for this user's status (implementation will be in websocket)
            await emit_user_status_event(
                user_id=user.id,
                username=user.username,
                old_status=old_status or UserStatus.OFFLINE.value,
                new_status=new_status,
                subscriber_user_ids=None,  # Will broadcast to all status subscribers
            )

        return new_status

    return None


async def update_user_activity(
    session: AsyncSession,
    user_id: int,
    cur_time: Optional[datetime] = None,
) -> None:
    """
    Update a user's last activity timestamp.

    This should be called from the API middleware on authenticated requests.
    """
    if cur_time is None:
        cur_time = datetime.now(timezone.utc)

    statement = select(User).where(User.id == user_id)
    results = await session.exec(statement)
    user = results.first()

    if user:
        user.last_activity = cur_time
        session.add(user)
        await session.commit()
        await session.refresh(user)

        # Check if status should change from AWAY to ONLINE
        if user.status == UserStatus.AWAY.value:
            await update_user_status(session, user, cur_time)


async def set_user_manual_status(
    session: AsyncSession,
    user: User,
    status: Optional[str],
    cur_time: Optional[datetime] = None,
) -> str:
    """
    Set a user's manual status or clear it.

    Accepted values:

    - ``None`` or ``"online"``: clear the manual override and let
      :func:`compute_user_status` derive the live status from session
      activity (the user reverts to plain ONLINE / AWAY / OFFLINE).
    - ``"away"``, ``"busy"``, ``"dnd"``, ``"invisible"``, ``"offline"``:
      set as the manual override.

    Returns the new effective status.
    """
    if cur_time is None:
        cur_time = datetime.now(timezone.utc)

    # Normalize: "online" is equivalent to clearing the manual override.
    if status == UserStatus.ONLINE.value:
        status = None

    # Validate status
    valid_manual_statuses = {
        UserStatus.AWAY.value,
        UserStatus.BUSY.value,
        UserStatus.DND.value,
        UserStatus.INVISIBLE.value,
        UserStatus.OFFLINE.value,
        None,
    }
    if status not in valid_manual_statuses:
        raise ValueError(f"Invalid manual status: {status}")

    old_status = user.status
    user.manual_status = status

    # Recompute status
    new_status = await compute_user_status(session, user, cur_time)
    user.status = new_status

    session.add(user)
    await session.commit()
    await session.refresh(user)

    # Emit status change event if status changed
    if new_status != old_status:
        from txwtf.core.events import emit_user_status_event

        await emit_user_status_event(
            user_id=user.id,
            username=user.username,
            old_status=old_status or UserStatus.OFFLINE.value,
            new_status=new_status,
            subscriber_user_ids=None,
        )

    return new_status


_DECOY_PASSWORD_HASH: Optional[str] = None


def _decoy_password_hash() -> str:
    """A real hash of a random secret, used when the username does not exist.

    Verifying against this costs exactly what verifying a genuine password
    costs, so an unknown username is indistinguishable by response time from a
    known one with the wrong password. Built once, lazily, because generating
    it is itself expensive.
    """
    global _DECOY_PASSWORD_HASH
    if _DECOY_PASSWORD_HASH is None:
        _DECOY_PASSWORD_HASH = generate_password_hash(secrets.token_urlsafe(32))
    return _DECOY_PASSWORD_HASH


async def execute_login(
    session: AsyncSession,
    username: str,
    password: str,
    jwt_secret: str,
    jwt_algorithm: str,
    request: Optional[Any] = None,
    expire_delta: timedelta = timedelta(hours=1),
    cur_time: Optional[datetime] = None,
) -> Tuple[User, Dict[str, Any]]:
    """
    Record a login and execute a provided login function if the supplied
    credentials are correct. Returns a tuple of the User record and
    a signed token.
    """
    statement = select(User).where(User.username == username)
    results = await session.exec(statement)
    user = None
    try:
        user = results.one()
    except NoResultFound:
        pass

    # Take the user-supplied password, hash it, and compare it to the hash in
    # the database.
    #
    # Two things this must NOT do, both of which it used to:
    #
    # 1. Return early when the username is unknown. The hash is a deliberately
    #    expensive scrypt, so "no such user" answering in microseconds while a
    #    real username takes ~100ms is a username-enumeration oracle. An
    #    unknown user now pays the same cost against a decoy hash.
    # 2. Run the hash on the event loop. It is ~100ms of pure CPU with no
    #    await point, so concurrent logins serialize behind each other and
    #    freeze every other request on the worker. It runs on a thread now.
    password_hash = user.password if user is not None else _decoy_password_hash()
    password_ok = await anyio.to_thread.run_sync(
        check_password_hash, password_hash, password or ""
    )

    # One error for an unknown username, a wrong password and a shadow
    # account, so the response does not tell a caller which usernames exist.
    #
    # A shadow account stands in for someone whose credentials live on a peer
    # instance; it has no usable password and must only ever be authenticated
    # by its home instance (see txwtf.core.fed_auth). Refused explicitly rather
    # than relying on the placeholder hash never matching -- a future change to
    # how shadow accounts are seeded must not quietly become a login bypass.
    # Country policy (TRAFFIC_ANALYTICS.md, section 7). From a refused
    # country the password is checked as above, but only an exempt account
    # goes on; every other attempt gets the country refusal, right password
    # or not, so the refusal says nothing about the account. Exemption is
    # looked up whatever the password, so its cost is no oracle either.
    if country_policy.pending_refusal(request) is not None:
        await country_policy.check_login(
            session, request, user.id if user is not None else None
        )
        if user is None or not password_ok or user.home_domain or user.is_guest:
            country_policy.refuse(request)

    # A guest (txwtf.core.guests) has no password either: it signs in with
    # its device key, at /guest/login.
    if user is None or not password_ok or user.home_domain or user.is_guest:
        raise LoginError(ErrorCode.InvalidCredentials, "Access denied!")

    # Opt-in email second factor (#16). The password is correct, but the
    # session is NOT launched yet: the caller gets a challenge handle instead
    # of a token and must finish through verify_login_2fa. The flag is only
    # honoured while the email is verified -- an unverified address cannot
    # receive the code, so it would lock the owner out rather than protect
    # them (update_user refuses to turn it on in that state, and clears it
    # again when the address changes). A disabled account is not challenged
    # either: _complete_login rejects it the same way it always has, and
    # emailing a code to an account that cannot finish the login would only
    # spend an email and a log entry on it.
    if user.login_2fa_email_enabled and user.email_verified and user.enabled:
        challenge = await _issue_login_2fa_challenge(
            session, user, request, expire_delta, cur_time
        )
        return user, challenge

    return await _complete_login(
        session, user, jwt_secret, jwt_algorithm, request, expire_delta, cur_time
    )


# How long an emailed sign-in code stays valid, and how many wrong guesses
# burn it. 5 minutes x 5 guesses against a 6-digit code is a 1-in-200,000
# chance per challenge; the per-address and per-challenge rate limits cap
# how many challenges an attacker can even open.
LOGIN_2FA_CODE_TTL = timedelta(minutes=5)
LOGIN_2FA_MAX_ATTEMPTS = 5
LOGIN_2FA_RELATED_TYPE = "login_2fa"

# Generic message for every second-step failure: wrong code, expired, burned,
# unknown or reused challenge. One message means a caller cannot tell which
# of those happened (no challenge/user enumeration).
_LOGIN_2FA_REJECT_MSG = "Invalid or expired sign-in code"


async def _issue_login_2fa_challenge(
    session: AsyncSession,
    user: User,
    request: Optional[Any],
    expire_delta: timedelta,
    cur_time: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Email a 6-digit sign-in code and return the challenge payload.

    The code is stored only as a keyed/salted hash (``code_hash``); the
    opaque challenge handle the client echoes back lives in the ``code``
    column, which the EmailVerification-backed flows otherwise leave empty.
    The handle alone is worthless without the emailed code, and it is only
    ever handed to whoever just proved the password. The requested token
    lifetime rides along in ``related_id`` so the second step honours it.

    Any previous open challenge for the user is invalidated first, so only
    the most recently emailed code works.
    """
    from txwtf.core.email import (
        get_email_config_from_settings,
        send_login_2fa_email,
    )
    from txwtf.core.model import EmailVerification, EmailVerificationPurpose

    now = cur_time or datetime.now(timezone.utc)

    open_stmt = (
        select(EmailVerification)
        .where(EmailVerification.user_id == user.id)
        .where(EmailVerification.purpose == EmailVerificationPurpose.LOGIN_2FA)
        .where(EmailVerification.verified == False)  # noqa: E712
    )
    for previous in (await session.exec(open_stmt)).all():
        previous.verified = True
        previous.verified_at = now
        session.add(previous)

    code = str(secrets.randbelow(900000) + 100000)
    # 24 random bytes -> 32 url-safe chars, the width of the ``code`` column.
    challenge = secrets.token_urlsafe(24)
    expires_at = now + LOGIN_2FA_CODE_TTL

    verification = EmailVerification(
        user_id=user.id,
        email=user.email,
        purpose=EmailVerificationPurpose.LOGIN_2FA,
        code=challenge,
        code_hash=_hash_verification_code(code),
        related_id=int(expire_delta.total_seconds()),
        related_type=LOGIN_2FA_RELATED_TYPE,
        expires_at=expires_at,
        max_attempts=LOGIN_2FA_MAX_ATTEMPTS,
        ip_address=remote_addr(request) if request is not None else None,
    )
    session.add(verification)
    await session.commit()

    sent = False
    email_config = await get_email_config_from_settings(session)
    if email_config.smtp_configured:
        site_name = (
            await get_setting(
                session, "site_title", default="tx.wtf", check_ownership=False
            )
            or "tx.wtf"
        )
        sent = await send_login_2fa_email(
            email_config,
            user.email,
            user.username,
            code,
            site_name=site_name,
            expires_minutes=int(LOGIN_2FA_CODE_TTL.total_seconds() // 60),
        )

    if not sent:
        # Never claim a code was sent when it was not: burn the challenge so
        # it cannot be completed and tell the caller plainly. The password
        # check still passed, so the attempt is logged either way -- an SMTP
        # outage must not leave a hole in the audit trail.
        verification.verified = True
        verification.verified_at = now
        session.add(verification)
        await session.commit()
        await log_system_change(
            session,
            SystemLogEventCode.LoginTwoFactorChallenged,
            "user {} [{}] passed password check from {}; sign-in code email "
            "could not be sent, challenge burned".format(
                user.username, user.id, remote_addr(request) if request else None
            ),
            request,
            now,
            user.id,
        )
        raise LoginError(
            ErrorCode.GenericError,
            "Could not send the sign-in code email; try again later or "
            "contact an administrator",
        )

    await log_system_change(
        session,
        SystemLogEventCode.LoginTwoFactorChallenged,
        "user {} [{}] passed password check from {}; emailed sign-in code".format(
            user.username, user.id, remote_addr(request) if request else None
        ),
        request,
        now,
        user.id,
    )

    return {
        "two_factor_required": True,
        "method": "email",
        "challenge": challenge,
        "expires_in": int(LOGIN_2FA_CODE_TTL.total_seconds()),
    }


async def verify_login_2fa(
    session: AsyncSession,
    challenge: str,
    code: str,
    jwt_secret: str,
    jwt_algorithm: str,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> Tuple[User, Dict[str, Any]]:
    """
    Finish a login whose password step returned a two-factor challenge.

    Looks up the open LOGIN_2FA record by its opaque challenge handle and
    compares the submitted code in constant time against the stored hash.
    A wrong code counts against the record's attempts and burns it at
    ``max_attempts``; expiry, burn, reuse and unknown handles all fail with
    the same generic message. On success the challenge is consumed and the
    session is launched exactly as a normal login (same log/session side
    effects, same return shape).
    """
    from txwtf.core.model import EmailVerification, EmailVerificationPurpose

    now = cur_time or datetime.now(timezone.utc)
    challenge = (challenge or "").strip()
    if not challenge or len(challenge) > 64:
        raise LoginError(ErrorCode.InvalidInput, _LOGIN_2FA_REJECT_MSG)

    v_stmt = (
        select(EmailVerification)
        .where(EmailVerification.purpose == EmailVerificationPurpose.LOGIN_2FA)
        .where(EmailVerification.code == challenge)
        .where(EmailVerification.verified == False)  # noqa: E712
    )
    verification = (await session.exec(v_stmt)).first()
    if verification is None:
        country_policy.refuse(request)
        raise LoginError(ErrorCode.InvalidInput, _LOGIN_2FA_REJECT_MSG)
    # From a refused country, only an exempt account's code is checked.
    await country_policy.check_login(session, request, verification.user_id)

    async def _burn() -> None:
        verification.verified = True
        verification.verified_at = now
        session.add(verification)
        await session.commit()

    async def _reject(reason: str) -> None:
        await log_system_change(
            session,
            SystemLogEventCode.LoginTwoFactorFailed,
            "sign-in code rejected for user [{}] from {}: {}".format(
                verification.user_id,
                remote_addr(request) if request else None,
                reason,
            ),
            request,
            now,
            verification.user_id,
        )
        raise LoginError(ErrorCode.InvalidInput, _LOGIN_2FA_REJECT_MSG)

    expires_at = verification.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at is not None and now > expires_at:
        await _burn()
        await _reject("expired")

    if verification.attempts >= verification.max_attempts:
        await _burn()
        await _reject("too many attempts")

    if not _verify_verification_code(code or "", verification.code_hash):
        verification.attempts += 1
        burned = verification.attempts >= verification.max_attempts
        if burned:
            verification.verified = True
            verification.verified_at = now
        session.add(verification)
        await session.commit()
        await _reject("wrong code (burned)" if burned else "wrong code")

    # Consume the challenge before launching the session so a replay of the
    # same handle+code finds it already used.
    await _burn()

    user_stmt = select(User).where(User.id == verification.user_id)
    user = (await session.exec(user_stmt)).first()
    if user is None:
        raise LoginError(ErrorCode.InvalidInput, _LOGIN_2FA_REJECT_MSG)

    expire_delta = timedelta(hours=1)
    if verification.related_id:
        expire_delta = timedelta(seconds=int(verification.related_id))

    return await _complete_login(
        session, user, jwt_secret, jwt_algorithm, request, expire_delta, cur_time
    )


async def execute_oidc_login(
    session: AsyncSession,
    access_token: str,
    jwt_secret: str,
    jwt_algorithm: str,
    request: Optional[Any] = None,
    expire_delta: Optional[timedelta] = None,
    cur_time: Optional[datetime] = None,
) -> Tuple[User, Dict[str, Any]]:
    """
    Sign in to the API with an access token from this deployment's OIDC
    provider, instead of a password.

    The token must carry ``txwtf.api`` and belong to a first-party client (see
    :func:`txwtf.core.oidc_flow.resolve_api_session_grant`); anything else
    raises :class:`txwtf.core.oidc_flow.OIDCFlowError`. The session it launches
    is an ordinary AuthorizedSession, revocable like any other and labelled
    with the application's name, with the same side effects as a password
    login.

    This is how a person with no local password signs in to the API: a user
    brokered from a peer instance (a shadow account) authenticates at their
    home instance through ``/oauth/authorize`` and arrives here with a token.
    The password and second factor were checked by whoever issued the token,
    so neither is asked for again.

    ``expire_delta`` defaults to one hour and is capped at the refresh-token
    lifetime: the session should not outlive the grant it came from.
    """
    from txwtf.core import oidc_flow

    try:
        _record, client, user = await oidc_flow.resolve_api_session_grant(
            session, access_token
        )
    except oidc_flow.OIDCFlowError:
        # From a refused country a bad token gets the same refusal as a good
        # one for an account that isn't exempt.
        country_policy.refuse(request)
        raise
    cap = timedelta(seconds=oidc_flow.REFRESH_TOKEN_TTL_SECONDS)
    if expire_delta is None or expire_delta <= timedelta(0):
        expire_delta = timedelta(hours=1)
    expire_delta = min(expire_delta, cap)
    return await _complete_login(
        session,
        user,
        jwt_secret,
        jwt_algorithm,
        request,
        expire_delta,
        cur_time,
        oidc_client=client,
    )


async def _complete_login(
    session: AsyncSession,
    user: User,
    jwt_secret: str,
    jwt_algorithm: str,
    request: Optional[Any],
    expire_delta: timedelta,
    cur_time: Optional[datetime],
    oidc_client: Optional[Any] = None,
) -> Tuple[User, Dict[str, Any]]:
    """Launch the session and record the login for an authenticated user.

    The tail of execute_login, shared with verify_login_2fa and
    execute_oidc_login so the second factor and the OIDC exchange have exactly
    the same side effects as a plain login.
    """
    # Every login ends here, so this is where the country policy's login rule
    # holds whatever the way in: no session for an account that isn't exempt.
    await country_policy.check_login(session, request, user.id)

    token_payload = await authorized_session_launch(
        session,
        user.id,
        jwt_secret,
        jwt_algorithm,
        request,
        expire_delta,
        cur_time,
        oidc_client_id=oidc_client.client_id if oidc_client is not None else None,
        oidc_client_name=(oidc_client.client_name if oidc_client is not None else None),
    )

    if cur_time is None:
        cur_time = datetime.now(timezone.utc)

    now = cur_time
    ip_addr = remote_addr(request)
    user.last_login = now
    user.last_login_addr = ip_addr
    user.last_activity = now  # Update activity on login

    # Look up geolocation for the IP address
    try:
        from .geo import lookup_ip

        geo = lookup_ip(ip_addr)
        if geo:
            if geo.country_code:
                user.last_login_country = geo.country_code
            if geo.timezone:
                user.timezone = geo.timezone
    except Exception:
        # GeoIP lookup failed - continue without updating country/timezone
        pass

    via = (
        " through {} ({})".format(oidc_client.client_name, oidc_client.client_id)
        if oidc_client is not None
        else ""
    )
    await log_system_change(
        session,
        SystemLogEventCode.UserLogin,
        "user {} [{}] logged in from {}{}".format(
            user.username, user.id, remote_addr(request), via
        ),
        request,
        now,
        user.id,
    )

    await session.refresh(user)

    # Update user status to ONLINE (or their manual status)
    await update_user_status(session, user, now)

    # Emit user login event
    await emit_user_event(
        EventType.USER_LOGIN,
        user_id=user.id,
        data={
            "username": user.username,
            "ip_address": remote_addr(request),
        },
    )

    return user, token_payload


async def execute_logout(
    session: AsyncSession,
    session_uuid: str,
    jwt_secret: str,
    current_user: User,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
):
    """
    Record a logout and execute logout by invalidating the session
    by its uuid.
    """
    if cur_time is None:
        cur_time = datetime.now(timezone.utc)

    await authorized_session_verify(session, session_uuid, jwt_secret)

    await log_system_change(
        session,
        SystemLogEventCode.UserLogout,
        "user {} [{}] logged out from {}".format(
            current_user.username, current_user.id, remote_addr(request)
        ),
        request,
        cur_time,
        current_user.id,
    )

    await authorized_session_deactivate(session, session_uuid, request, cur_time)

    # Refresh user to get current state and update status
    await session.refresh(current_user)
    await update_user_status(session, current_user, cur_time)

    # Emit user logout event
    await emit_user_event(
        EventType.USER_LOGOUT,
        user_id=current_user.id,
        data={
            "username": current_user.username,
            "ip_address": remote_addr(request),
        },
    )


async def get_user(
    session: AsyncSession,
    user_id: Optional[int] = None,
    username: Optional[str] = None,
    filter_password=False,
) -> Union[User, List[User]]:
    """
    Returns a user object from the database given a
    user_id or username. If neither are provided,
    returns a list of all users.

    Permission logic:
    - UserRead: Can read any user (admin)
    - UserReadSelf: Can read own profile
    - UserReadAsGroup: Can read users in groups where current user is admin
    - UserReadLimited: Can read any user but with limited fields (username, name, avatar_url only)
    """
    session_user_id = get_session_user(session)

    # Check permissions
    can_read_all = False
    can_read_self = False
    can_read_group = False
    can_read_limited = False

    try:
        await authorize_database_session(session, PermissionCode.UserRead)
        can_read_all = True
    except PermissionError:
        pass

    if not can_read_all:
        try:
            await authorize_database_session(session, PermissionCode.UserReadSelf)
            can_read_self = True
        except PermissionError:
            pass

    if not can_read_all:
        try:
            await authorize_database_session(session, PermissionCode.UserReadAsGroup)
            can_read_group = True
        except PermissionError:
            pass

    # Check UserReadLimited regardless of other permissions - it serves as a fallback
    try:
        await authorize_database_session(session, PermissionCode.UserReadLimited)
        can_read_limited = True
    except PermissionError:
        pass

    if (
        not can_read_all
        and not can_read_self
        and not can_read_group
        and not can_read_limited
    ):
        raise PermissionError(ErrorCode.AccessDenied, "No permission to read users")

    statement = select(User)
    if user_id is not None:
        statement = statement.where(User.id == user_id)
    if username is not None:  # TODO: check with regex...
        statement = statement.where(col(User.username).contains(username))
    results = await session.exec(statement)
    try:
        # TODO: pagination for large amounts of users
        users = results.all()

        # Filter based on permissions
        if not can_read_all:
            filtered_users = []
            for user in users:
                # Check if we can read this user
                if can_read_self and user.id == session_user_id:
                    filtered_users.append(user)
                elif can_read_group and await _is_user_group_admin_of(
                    session, session_user_id, user.id
                ):
                    filtered_users.append(user)
                elif can_read_limited:
                    # Limited read - filter to basic public fields
                    filtered_users.append(user)
            users = filtered_users

        if filter_password:
            for user in users:
                session.expunge(user)
                user.password = ""

        # For limited reads, clear sensitive fields
        if (
            can_read_limited
            and not can_read_all
            and not can_read_self
            and not can_read_group
        ):
            for user in users:
                if inspect(user).persistent:
                    session.expunge(user)
                user.password = ""
                user.email = ""
                # Note: enabled is a bool field, can't set to None
                # email_verified is the correct field name (not 'verified')
                user.email_verified = None
                user.alternate_email_verified = None

        if len(users) > 1:
            return users

        if len(users) == 0:
            raise UserError(ErrorCode.InvalidUser, "No user found")
        return users[0]

    except NoResultFound:
        raise UserError(ErrorCode.InvalidUser, "No user found")


async def get_users_paginated(
    session: AsyncSession,
    limit: int = 50,
    offset: int = 0,
    username: Optional[str] = None,
    name: Optional[str] = None,
    email: Optional[str] = None,
    email_domain: Optional[str] = None,
    group_id: Optional[int] = None,
    min_engagement_score: Optional[Decimal] = None,
    max_engagement_score: Optional[Decimal] = None,
    is_monetized: Optional[bool] = None,
    order_by: str = "id",
    order_desc: bool = False,
    filter_password: bool = True,
) -> Tuple[List[User], int]:
    """
    Returns a paginated list of users with optional filtering.

    Designed for systems with many users (potentially millions).

    Permission logic:
    - UserListRead: Full access to view all users (admin)
    - UserListReadAsGroup: Can only read users who share at least one group
    - No permission: Access denied (401)

    Args:
        session: Database session
        limit: Maximum number of users to return (default 50)
        offset: Number of users to skip (default 0)
        username: Filter by username (partial match, case-insensitive)
        name: Filter by name (partial match, case-insensitive)
        email: Filter by email (partial match, case-insensitive)
        email_domain: Filter by email domain (e.g., "example.com")
        group_id: Filter by group membership
        order_by: Field to order by ("id", "username", "name", "email",
            "created_time", "last_login", "last_activity")
        order_desc: Whether to order descending (default False)
        filter_password: Whether to clear password field (default True)

    Returns:
        Tuple of (list of users, total count matching filters)
    """
    session_user_id = get_session_user(session)

    if not session_user_id:
        raise PermissionError(
            ErrorCode.AccessDenied, "Must be logged in to view user list"
        )

    # Check permissions - UserListRead (full access) or UserListReadAsGroup (group-filtered)
    can_read_all = False
    can_read_group = False

    try:
        await authorize_database_session(session, PermissionCode.UserListRead)
        can_read_all = True
    except PermissionError:
        pass

    if not can_read_all:
        try:
            await authorize_database_session(
                session, PermissionCode.UserListReadAsGroup
            )
            can_read_group = True
        except PermissionError:
            pass

    if not can_read_all and not can_read_group:
        raise PermissionError(ErrorCode.AccessDenied, "No permission to read user list")

    # If user can only read group users, get the set of allowed user IDs
    allowed_user_ids = None
    if can_read_group and not can_read_all:
        user_groups = await _get_users_groups(session, session_user_id)
        shared_group_ids = [g.id for g in user_groups]

        if not shared_group_ids:
            # User is in no groups, can only see themselves
            allowed_user_ids = {session_user_id}
        else:
            # Get all user IDs in the shared groups
            group_members_stmt = select(GroupAssociation.user_id).where(
                GroupAssociation.group_id.in_(shared_group_ids)
            )
            group_members_result = await session.exec(group_members_stmt)
            allowed_user_ids = set(group_members_result.all())
            # Always include self
            allowed_user_ids.add(session_user_id)

    # Build the base query
    statement = select(User)
    # Counted in the database, not by loading every matching user.
    count_statement = select(func.count(User.id))

    # Apply group-based filtering if needed
    if allowed_user_ids is not None:
        statement = statement.where(User.id.in_(allowed_user_ids))
        count_statement = count_statement.where(User.id.in_(allowed_user_ids))

    # Apply filters
    if username is not None:
        statement = statement.where(col(User.username).ilike(f"%{username}%"))
        count_statement = count_statement.where(
            col(User.username).ilike(f"%{username}%")
        )

    if name is not None:
        statement = statement.where(col(User.name).ilike(f"%{name}%"))
        count_statement = count_statement.where(col(User.name).ilike(f"%{name}%"))

    if email is not None:
        statement = statement.where(col(User.email).ilike(f"%{email}%"))
        count_statement = count_statement.where(col(User.email).ilike(f"%{email}%"))

    if email_domain is not None:
        statement = statement.where(col(User.email).ilike(f"%@{email_domain}"))
        count_statement = count_statement.where(
            col(User.email).ilike(f"%@{email_domain}")
        )

    if group_id is not None:
        # Join with GroupAssociation to filter by group membership
        statement = statement.join(
            GroupAssociation, User.id == GroupAssociation.user_id
        ).where(GroupAssociation.group_id == group_id)
        count_statement = count_statement.join(
            GroupAssociation, User.id == GroupAssociation.user_id
        ).where(GroupAssociation.group_id == group_id)

    if min_engagement_score is not None:
        statement = statement.where(User.engagement_score >= min_engagement_score)
        count_statement = count_statement.where(
            User.engagement_score >= min_engagement_score
        )

    if max_engagement_score is not None:
        statement = statement.where(User.engagement_score <= max_engagement_score)
        count_statement = count_statement.where(
            User.engagement_score <= max_engagement_score
        )

    if is_monetized is not None:
        statement = statement.where(User.is_monetized == is_monetized)
        count_statement = count_statement.where(User.is_monetized == is_monetized)

    # Get total count (before pagination)
    total_count = (await session.exec(count_statement)).one()

    # Apply ordering
    order_column = User.id
    if order_by == "username":
        order_column = User.username
    elif order_by == "name":
        order_column = User.name
    elif order_by == "email":
        order_column = User.email
    elif order_by == "created_time":
        order_column = User.created_time
    elif order_by == "last_login":
        order_column = User.last_login
    elif order_by == "last_activity":
        order_column = User.last_activity
    elif order_by == "engagement_score":
        order_column = User.engagement_score

    # Sort NULLs last in a cross-database way (MySQL has no NULLS LAST syntax)
    # so users with no recorded activity/login don't float to the top.
    nulls_last_expr = col(order_column).is_(None)

    if order_desc:
        statement = statement.order_by(nulls_last_expr.asc(), order_column.desc())
    else:
        statement = statement.order_by(nulls_last_expr.asc(), order_column.asc())

    # Apply pagination
    statement = statement.offset(offset).limit(max(1, min(limit, 1000)))

    results = await session.exec(statement)
    users = results.all()

    if filter_password:
        for user in users:
            session.expunge(user)
            user.password = ""

    return users, total_count


async def _get_groups(session: AsyncSession) -> List[Group]:
    statement = select(Group)
    results = await session.exec(statement.order_by(Group.id.asc()))
    return results.all()


async def _real_user_count(session: AsyncSession) -> int:
    """Count real (non-system) users.

    Excludes the reserved system principal (id 0, the ``__system__`` user).
    Used to detect the one-time bootstrap window: authorization is only
    ungated when the instance is genuinely uninitialized (no real users yet).
    """
    statement = select(func.count()).select_from(User).where(User.id != 0)
    result = await session.exec(statement)
    return int(result.one())


async def get_groups(session: AsyncSession) -> List[Group]:
    """
    Returns a list of Group objects from the database.
    """
    await authorize_database_session(session, PermissionCode.GroupsRead)
    return await _get_groups(session)


async def get_group(
    session: AsyncSession,
    group_id: Optional[int] = None,
    group_name: Optional[str] = None,
) -> Union[Group, List[Group]]:
    """
    Returns a Group object that matches group_id or group_name.
    """
    if group_id is None and group_name is None:
        await authorize_database_session(session, PermissionCode.GroupsRead)

    await authorize_database_session(session, PermissionCode.GroupRead)

    statement = select(Group)
    if group_name is not None:
        statement = statement.where(Group.name == group_name)
    if group_id is not None:
        statement = statement.where(Group.id == group_id)
    results = await session.exec(statement.order_by(Group.id.asc()))
    try:
        if group_name is None and group_id is None:
            # TODO: pagination for large amounts of groups
            return results.all()
        return results.one()
    except NoResultFound:
        raise GroupError(
            ErrorCode.InvalidGroup,
            "Cannot find group {} [{}]".format(group_name, group_id),
        )


async def _get_group(
    session: AsyncSession,
    group_id: Optional[int] = None,
    group_name: Optional[str] = None,
) -> Group:
    """
    Internal function to get a group without authorization checks.
    """
    statement = select(Group)
    if group_name is not None:
        statement = statement.where(Group.name == group_name)
    if group_id is not None:
        statement = statement.where(Group.id == group_id)
    results = await session.exec(statement.order_by(Group.id.asc()))
    try:
        return results.one()
    except NoResultFound:
        raise GroupError(
            ErrorCode.InvalidGroup,
            "Cannot find group {} [{}]".format(group_name, group_id),
        )


async def _has_group(
    session: AsyncSession,
    group_id: Optional[int] = None,
    group_name: Optional[str] = None,
) -> bool:
    statement = select(Group)
    if group_name is not None:
        statement = statement.where(Group.name == group_name)
    if group_id is not None:
        statement = statement.where(Group.id == group_id)
    results = await session.exec(statement.order_by(Group.id.asc()))
    group = None
    try:
        group = results.one()
    except NoResultFound:
        pass
    return group is not None


async def has_group(
    session: AsyncSession,
    group_id: Optional[int] = None,
    group_name: Optional[str] = None,
) -> bool:
    """
    Returns whether a group exists.
    """
    await authorize_database_session(session, PermissionCode.GroupHas)

    return await _has_group(session, group_id, group_name)


def set_session_user(session: AsyncSession, user_id: int) -> None:
    """
    Sets the user ID associated with this session.
    Used for testing and when the session user needs to change mid-session.
    """
    session.__user_id = user_id


def get_session_user(session: AsyncSession) -> int:
    """
    Returns the user ID associated with this session, or zero
    for root if there is none.
    """
    if hasattr(session, "__user_id"):
        return session.__user_id
    return 0


async def create_group(
    session: AsyncSession,
    name: str,
    desc: Optional[str] = None,
    permissions: List[PermissionCode] = [],
    add_creator_to_group=False,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> Group:
    await authorize_database_session(session, PermissionCode.GroupCreate)

    if await _has_group(session, group_name=name):
        raise GroupError(ErrorCode.GroupExists, "Group {} already exists".format(name))

    session_user = get_session_user(session)

    group = await create_system_object(
        session, Group, name=name, desc=desc, creator_user_id=session_user
    )
    await session.refresh(group)

    if permissions:
        await _add_group_permission(session, group.id, permissions, request, cur_time)

    if add_creator_to_group:
        await _add_user_to_group(
            session,
            group.id,
            session_user,
            request,
            cur_time,
            is_group_admin=True,  # Creator is automatically a group admin
        )

    await log_system_change(
        session,
        SystemLogEventCode.GroupCreate,
        "creating new group {} [{}]".format(group.name, group.id),
        request,
        cur_time,
    )

    return group


async def remove_group(
    session: AsyncSession,
    name: str,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> None:
    await authorize_database_session(session, PermissionCode.GroupRemove)

    if not await has_group(session, group_name=name):
        raise GroupError(ErrorCode.InvalidGroup, "Group {} doesn't exist".format(name))

    group = await get_group(session, group_name=name)

    await log_system_change(
        session,
        SystemLogEventCode.GroupDelete,
        "deleting group {} [{}]".format(group.name, group.id),
        request,
        cur_time,
    )

    statement = select(GroupAssociation).where(GroupAssociation.group_id == group.id)
    results = await session.exec(statement)
    for ga in results.all():
        await session.delete(ga)
    await session.delete(group)
    await session.commit()


async def get_group_description(session: AsyncSession, name: str) -> str:
    """
    Returns the description of the specified group.
    """
    await authorize_database_session(session, PermissionCode.GroupReadDescription)

    group = await get_group(session, group_name=name)
    return group.desc


async def set_group_description(
    session: AsyncSession,
    name: str,
    desc: str,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> Group:
    """
    Sets the specified group's description.

    Permission logic:
    - GroupWriteDescription: Can write description for any group (super admin)
    - GroupWriteDescriptionAsGroup: Can write description for groups you're an admin of
    """
    can_write_all = False
    can_write_as_group = False
    session_user_id = get_session_user(session)

    try:
        await authorize_database_session(session, PermissionCode.GroupWriteDescription)
        can_write_all = True
    except PermissionError:
        pass

    if not can_write_all:
        try:
            await authorize_database_session(
                session, PermissionCode.GroupWriteDescriptionAsGroup
            )
            can_write_as_group = True
        except PermissionError:
            pass

    if not can_write_all and not can_write_as_group:
        raise PermissionError(
            ErrorCode.AccessDenied, "No permission to write group description"
        )

    group = await _get_group(session, group_name=name)

    # If using AsGroup permission, verify the user is a group admin for this group
    if can_write_as_group and not can_write_all:
        if not await _is_user_group_admin(session, group.id, session_user_id):
            raise PermissionError(
                ErrorCode.AccessDenied,
                "You must be a group admin to modify this group's description",
            )

    group.desc = desc
    await session.commit()

    await log_system_change(
        session,
        SystemLogEventCode.GroupUpdateDescription,
        "updating description of group {} to '{}'".format(group.name, desc),
        request,
        cur_time,
    )

    return group


async def _is_user_in_group(session: AsyncSession, group_id: int, user_id: int) -> bool:
    if not await _has_group(session, group_id=group_id):
        raise GroupError(
            ErrorCode.InvalidGroup, "Group {} doesn't exist".format(group_id)
        )

    statement = (
        select(GroupAssociation)
        .where(GroupAssociation.group_id == group_id)
        .where(GroupAssociation.user_id == user_id)
    )
    results = await session.exec(statement)
    ga = None
    try:
        ga = results.one()
    except NoResultFound:
        pass
    return ga is not None


async def is_user_in_group(session: AsyncSession, group_id: int, user_id: int) -> bool:
    """
    Return whether a user is a member of the specified group.
    """
    await authorize_database_session(session, PermissionCode.GroupHasUser)

    return await _is_user_in_group(session, group_id, user_id)


async def is_group_admin(session: AsyncSession, group_id: int, user_id: int) -> bool:
    """
    Return whether a user is a group admin for the specified group.

    Public wrapper for _is_user_group_admin.
    """
    return await _is_user_group_admin(session, group_id, user_id)


async def _is_user_group_admin(
    session: AsyncSession, group_id: int, user_id: int
) -> bool:
    """
    Return whether a user is a group admin for the specified group.

    Args:
        session: Database session
        group_id: ID of the group
        user_id: ID of the user

    Returns:
        True if the user is a group admin for this group, False otherwise
    """
    if not await _has_group(session, group_id=group_id):
        return False

    statement = (
        select(GroupAssociation)
        .where(GroupAssociation.group_id == group_id)
        .where(GroupAssociation.user_id == user_id)
        .where(GroupAssociation.is_group_admin == True)
    )
    results = await session.exec(statement)
    ga = None
    try:
        ga = results.one()
    except NoResultFound:
        pass
    return ga is not None


async def _is_user_group_admin_of(
    session: AsyncSession, admin_user_id: int, target_user_id: int
) -> bool:
    """
    Return whether admin_user is a group admin of any group that target_user belongs to.

    This is used for AsGroup permission checks where a group admin can manage
    users within their groups.

    Args:
        session: Database session
        admin_user_id: ID of the potential group admin
        target_user_id: ID of the target user

    Returns:
        True if admin_user is a group admin for any group containing target_user
    """
    # Get all groups where admin_user is a group admin
    admin_groups_stmt = (
        select(GroupAssociation.group_id)
        .where(GroupAssociation.user_id == admin_user_id)
        .where(GroupAssociation.is_group_admin == True)
    )
    admin_groups_result = await session.exec(admin_groups_stmt)
    admin_group_ids = set(admin_groups_result.all())

    if not admin_group_ids:
        return False

    # Get all groups that target_user belongs to
    target_groups_stmt = select(GroupAssociation.group_id).where(
        GroupAssociation.user_id == target_user_id
    )
    target_groups_result = await session.exec(target_groups_stmt)
    target_group_ids = set(target_groups_result.all())

    # Check if there's any overlap
    return bool(admin_group_ids & target_group_ids)


async def _get_groups_where_user_is_admin(
    session: AsyncSession, user_id: int
) -> List[Group]:
    """
    Return all groups where the user is a group admin.

    Args:
        session: Database session
        user_id: ID of the user

    Returns:
        List of Group objects where the user is a group admin
    """
    statement = (
        select(GroupAssociation)
        .where(GroupAssociation.user_id == user_id)
        .where(GroupAssociation.is_group_admin == True)
    )
    results = await session.exec(statement)

    group_list = []
    for ga in results.all():
        group_stmt = select(Group).where(Group.id == ga.group_id)
        group = (await session.exec(group_stmt)).one()
        group_list.append(group)

    return group_list


async def _add_user_to_group(
    session: AsyncSession,
    group_id: int,
    user_id: int,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
    is_group_admin: bool = False,
    do_commit: bool = True,
) -> GroupAssociation:
    if await _is_user_in_group(session, group_id, user_id):
        raise GroupError(
            ErrorCode.GroupHasUser,
            "Group {} already has user {}".format(group_id, user_id),
        )

    ga = GroupAssociation(
        group_id=group_id, user_id=user_id, is_group_admin=is_group_admin
    )
    session.add(ga)
    if do_commit:
        await session.commit()
        await session.refresh(ga)

    await log_system_change(
        session,
        SystemLogEventCode.GroupAddUser,
        "added user {} to group {}{}".format(
            user_id, group_id, " as admin" if is_group_admin else ""
        ),
        request,
        cur_time,
        user_id,
    )

    return ga


async def add_user_to_group(
    session: AsyncSession,
    group_id: int,
    user_id: int,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
    is_group_admin: bool = False,
    do_commit: bool = True,
) -> GroupAssociation:
    """
    Adds a user to a group. The user inherits the group's permissions.

    Permission logic:
    - GroupAddUser: Can add users to any group (super admin)
    - GroupAddUserAsGroup: Can add users to groups you're an admin of

    Args:
        session: Database session
        group_id: ID of the group to add the user to
        user_id: ID of the user to add
        request: Optional request object for logging
        cur_time: Optional current time for logging
        is_group_admin: Whether the user should be a group admin
        do_commit: Whether to commit the transaction (default True)
    """
    can_add_all = False
    can_add_as_group = False
    session_user_id = get_session_user(session)

    try:
        await authorize_database_session(session, PermissionCode.GroupAddUser)
        can_add_all = True
    except PermissionError:
        pass

    if not can_add_all:
        try:
            await authorize_database_session(
                session, PermissionCode.GroupAddUserAsGroup
            )
            can_add_as_group = True
        except PermissionError:
            pass

    if not can_add_all and not can_add_as_group:
        raise PermissionError(
            ErrorCode.AccessDenied, "No permission to add users to groups"
        )

    # If using AsGroup permission, verify the user is a group admin for this group
    if can_add_as_group and not can_add_all:
        if not await _is_user_group_admin(session, group_id, session_user_id):
            raise PermissionError(
                ErrorCode.AccessDenied,
                "You must be a group admin to add users to this group",
            )

    return await _add_user_to_group(
        session, group_id, user_id, request, cur_time, is_group_admin, do_commit
    )


async def remove_user_from_group(
    session: AsyncSession,
    group_id: int,
    user_id: int,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> None:
    """
    Removes a user from a group.

    Permission logic:
    - GroupRemoveUser: Can remove users from any group (super admin)
    - GroupRemoveUserAsGroup: Can remove users from groups you're an admin of
    """
    can_remove_all = False
    can_remove_as_group = False
    session_user_id = get_session_user(session)

    try:
        await authorize_database_session(session, PermissionCode.GroupRemoveUser)
        can_remove_all = True
    except PermissionError:
        pass

    if not can_remove_all:
        try:
            await authorize_database_session(
                session, PermissionCode.GroupRemoveUserAsGroup
            )
            can_remove_as_group = True
        except PermissionError:
            pass

    if not can_remove_all and not can_remove_as_group:
        raise PermissionError(
            ErrorCode.AccessDenied, "No permission to remove users from groups"
        )

    # If using AsGroup permission, verify the user is a group admin for this group
    if can_remove_as_group and not can_remove_all:
        if not await _is_user_group_admin(session, group_id, session_user_id):
            raise PermissionError(
                ErrorCode.AccessDenied,
                "You must be a group admin to remove users from this group",
            )

    if not await _is_user_in_group(session, group_id, user_id):
        raise GroupError(
            ErrorCode.GroupMissingUser,
            "Group {} missing user {}".format(group_id, user_id),
        )

    await log_system_change(
        session,
        SystemLogEventCode.GroupRemoveUser,
        "removing user {} from group {}".format(user_id, group_id),
        request,
        cur_time,
        user_id,
    )

    statement = (
        select(GroupAssociation)
        .where(GroupAssociation.group_id == group_id)
        .where(GroupAssociation.user_id == user_id)
    )
    results = await session.exec(statement)
    for ga in results.all():
        await session.delete(ga)
    await session.commit()


async def set_user_group_admin(
    session: AsyncSession,
    group_id: int,
    user_id: int,
    is_group_admin: bool,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> GroupAssociation:
    """
    Sets whether a user is a group admin.

    Permission logic:
    - GroupAddUser: Can set group admin status in any group (super admin)
    - GroupAddUserAsGroup: Can set group admin status in groups you're an admin of

    Args:
        session: Database session
        group_id: ID of the group
        user_id: ID of the user
        is_group_admin: Whether the user should be a group admin
        request: Optional request object for logging
        cur_time: Optional current time for logging
    """
    can_modify_all = False
    can_modify_as_group = False
    session_user_id = get_session_user(session)

    try:
        await authorize_database_session(session, PermissionCode.GroupAddUser)
        can_modify_all = True
    except PermissionError:
        pass

    if not can_modify_all:
        try:
            await authorize_database_session(
                session, PermissionCode.GroupAddUserAsGroup
            )
            can_modify_as_group = True
        except PermissionError:
            pass

    if not can_modify_all and not can_modify_as_group:
        raise PermissionError(
            ErrorCode.AccessDenied, "No permission to modify group admin status"
        )

    # If using AsGroup permission, verify the user is a group admin for this group
    if can_modify_as_group and not can_modify_all:
        if not await _is_user_group_admin(session, group_id, session_user_id):
            raise PermissionError(
                ErrorCode.AccessDenied,
                "You must be a group admin to modify group admin status",
            )

    if not await _is_user_in_group(session, group_id, user_id):
        raise GroupError(
            ErrorCode.GroupMissingUser,
            "Group {} missing user {}".format(group_id, user_id),
        )

    statement = (
        select(GroupAssociation)
        .where(GroupAssociation.group_id == group_id)
        .where(GroupAssociation.user_id == user_id)
    )
    results = await session.exec(statement)
    ga = results.one()
    ga.is_group_admin = is_group_admin
    session.add(ga)
    await session.commit()
    await session.refresh(ga)

    await log_system_change(
        session,
        SystemLogEventCode.GroupAddUser,  # Reuse event code
        "set user {} group admin status to {} in group {}".format(
            user_id, is_group_admin, group_id
        ),
        request,
        cur_time,
        user_id,
    )

    return ga


async def set_user_admin(
    session: AsyncSession,
    user_id: int,
    is_admin: bool,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> User:
    """
    Sets whether a user is a system administrator (super admin).

    Permission logic:
    - Only super admins (is_admin=True) can grant/revoke admin status

    Args:
        session: Database session
        user_id: ID of the user to modify
        is_admin: Whether the user should be an admin
        request: Optional request object for logging
        cur_time: Optional current time for logging

    Returns:
        Updated User object
    """
    session_user_id = get_session_user(session)

    # Get the current user to check if they're an admin
    stmt = select(User).where(User.id == session_user_id)
    result = await session.exec(stmt)
    current_user = result.first()

    if not current_user or not current_user.is_admin:
        raise PermissionError(
            ErrorCode.AccessDenied, "Only administrators can modify admin status"
        )

    # Get the target user
    stmt = select(User).where(User.id == user_id)
    result = await session.exec(stmt)
    target_user = result.first()

    if not target_user:
        raise UserError(ErrorCode.UserNotFound, f"User {user_id} not found")

    # Prevent self-demotion if you're the last admin
    if user_id == session_user_id and not is_admin:
        # Check if there are other admins
        stmt = select(User).where(User.is_admin == True).where(User.id != user_id)
        result = await session.exec(stmt)
        other_admins = result.first()

        if not other_admins:
            raise UserError(
                ErrorCode.InvalidRequest,
                "Cannot remove admin status: you are the last administrator",
            )

    target_user.is_admin = is_admin
    session.add(target_user)
    await session.commit()
    await session.refresh(target_user)

    await log_system_change(
        session,
        SystemLogEventCode.UserUpdate,
        f"set user {user_id} ({target_user.username}) admin status to {is_admin}",
        request,
        cur_time,
        user_id,
    )

    return target_user


async def set_user_password(
    session: AsyncSession,
    user_id: int,
    new_password: str,
    force_change_on_login: bool = False,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> User:
    """
    Sets a user's password. Admin-only function.

    Permission logic:
    - Only super admins (is_admin=True) can set other users' passwords

    Args:
        session: Database session
        user_id: ID of the user whose password to set
        new_password: The new password to set
        force_change_on_login: Whether to force the user to change password on login
        request: Optional request object for logging
        cur_time: Optional current time for logging

    Returns:
        Updated User object
    """
    session_user_id = get_session_user(session)

    # Get the current user to check if they're an admin
    stmt = select(User).where(User.id == session_user_id)
    result = await session.exec(stmt)
    current_user = result.first()

    if not current_user or not current_user.is_admin:
        raise PermissionError(
            ErrorCode.AccessDenied, "Only administrators can set user passwords"
        )

    # Get the target user
    stmt = select(User).where(User.id == user_id)
    result = await session.exec(stmt)
    target_user = result.first()

    if not target_user:
        raise UserError(ErrorCode.UserNotFound, f"User {user_id} not found")

    # Hash the new password
    target_user.password = generate_password_hash(new_password)
    target_user.force_password_change = force_change_on_login
    session.add(target_user)
    await session.commit()
    await session.refresh(target_user)

    await log_system_change(
        session,
        SystemLogEventCode.UserUpdate,
        f"admin set password for user {user_id} ({target_user.username}), force_change={force_change_on_login}",
        request,
        cur_time,
        user_id,
    )

    return target_user


async def change_own_password(
    session: AsyncSession,
    current_password: str,
    new_password: str,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> User:
    """
    Allows a user to change their own password.

    Args:
        session: Database session
        current_password: The user's current password
        new_password: The new password to set
        request: Optional request object for logging
        cur_time: Optional current time for logging

    Returns:
        Updated User object
    """
    session_user_id = get_session_user(session)

    # Get the current user
    stmt = select(User).where(User.id == session_user_id)
    result = await session.exec(stmt)
    user = result.first()

    if not user:
        raise UserError(ErrorCode.UserNotFound, "User not found")

    # Verify current password
    if not check_password_hash(user.password, current_password):
        raise UserError(
            ErrorCode.UserPasswordIncorrect, "Current password is incorrect"
        )

    # Set new password and clear force_password_change flag
    user.password = generate_password_hash(new_password)
    user.force_password_change = False
    session.add(user)
    await session.commit()
    await session.refresh(user)

    await log_system_change(
        session,
        SystemLogEventCode.UserUpdate,
        f"user {session_user_id} ({user.username}) changed their password",
        request,
        cur_time,
        session_user_id,
    )

    return user


async def request_password_reset(
    session: AsyncSession,
    email: str,
    request: Optional[Any] = None,
) -> bool:
    """
    Start a forgot-password flow for the user with the given email.

    Always reports success to the caller (no account-enumeration leak).
    Returns True if an email was actually dispatched, False otherwise.
    A reset code is only generated for an existing user whose email has
    been verified.
    """
    import secrets as _secrets
    from txwtf.core.email import (
        get_email_config_from_settings,
        send_password_reset_email,
    )
    from txwtf.core.model import EmailVerification, EmailVerificationPurpose

    # SECURITY (timing/enumeration): the "valid email" path does a synchronous
    # SMTP send and is measurably slower than the "no such email" path. Enforce
    # a uniform minimum response time across every exit so valid vs. invalid
    # addresses cannot be distinguished by response timing.
    _t0 = time.monotonic()

    normalized = (email or "").strip().lower()
    if not normalized:
        await _uniform_response_delay(_t0)
        return False

    stmt = select(User).where(func.lower(User.email) == normalized)
    result = await session.exec(stmt)
    user = result.first()
    if user is None or not user.email_verified or not user.enabled:
        # Silent no-op: do not reveal whether the address is registered
        # or whether it has been verified.
        await _uniform_response_delay(_t0)
        return False

    code = str(_secrets.randbelow(900000) + 100000)
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(hours=1)

    verification = EmailVerification(
        user_id=user.id,
        email=user.email,
        purpose=EmailVerificationPurpose.PASSWORD_RESET,
        # SECURITY: never persist the plaintext code. Store only a keyed/salted
        # HMAC of it (see _hash_verification_code); the plaintext is emailed to
        # the user and otherwise discarded.
        code="",
        code_hash=_hash_verification_code(code),
        expires_at=expires_at,
    )
    session.add(verification)
    await session.commit()

    email_config = await get_email_config_from_settings(session)
    if not email_config.smtp_configured:
        await _uniform_response_delay(_t0)
        return False

    site_name = (
        await get_setting(
            session, "site_title", default="tx.wtf", check_ownership=False
        )
        or "tx.wtf"
    )
    sent = await send_password_reset_email(
        email_config,
        user.email,
        user.username,
        code,
        site_name=site_name,
    )

    await log_system_change(
        session,
        SystemLogEventCode.PasswordResetRequested,
        f"Password reset requested for {user.email}",
        request,
        user_id=user.id,
    )
    await _uniform_response_delay(_t0)
    return sent


async def confirm_password_reset(
    session: AsyncSession,
    email: str,
    code: str,
    new_password: str,
    request: Optional[Any] = None,
) -> User:
    """
    Complete a forgot-password flow.

    Validates the code against the most recent unused PASSWORD_RESET
    verification record for the user, enforces password policy, hashes
    and stores the new password, and marks the code as used.

    Brute-force protection: the code is looked up by user (not by code hash),
    then compared in constant time against the stored keyed/salted hash. Every
    failed attempt increments ``attempts`` on that specific record and, once
    ``attempts >= max_attempts`` is reached, the code is invalidated so it can
    no longer be guessed.
    """
    from txwtf.core.model import EmailVerification, EmailVerificationPurpose

    normalized = (email or "").strip().lower()
    if not normalized:
        raise UserError(ErrorCode.InvalidInput, "Email is required")

    stmt = select(User).where(func.lower(User.email) == normalized)
    result = await session.exec(stmt)
    user = result.first()
    if user is None:
        raise UserError(ErrorCode.InvalidInput, "Invalid reset code")

    # SECURITY: look up the code by user/purpose (NOT by the submitted code's
    # hash). Looking up by hash meant a wrong guess simply found no row and
    # never incremented ``attempts``, leaving max_attempts dead and the 6-digit
    # code brute-forceable. Bind attempts to the most recent pending record.
    now = datetime.now(timezone.utc)
    v_stmt = (
        select(EmailVerification)
        .where(EmailVerification.user_id == user.id)
        .where(EmailVerification.purpose == EmailVerificationPurpose.PASSWORD_RESET)
        .where(EmailVerification.verified == False)  # noqa: E712
        .order_by(EmailVerification.created_at.desc())
    )
    v_res = await session.exec(v_stmt)
    verification = v_res.first()
    if verification is None:
        raise UserError(ErrorCode.InvalidInput, "Invalid reset code")

    expires_at = verification.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at is not None and now > expires_at:
        raise UserError(ErrorCode.InvalidInput, "Reset code has expired")

    # Already locked out from prior failed guesses: invalidate and reject.
    if verification.attempts >= verification.max_attempts:
        verification.verified = True  # invalidate so it can't be guessed further
        verification.verified_at = now
        session.add(verification)
        await session.commit()
        raise UserError(ErrorCode.InvalidInput, "Invalid reset code")

    # Constant-time compare against the stored keyed/salted hash.
    if not _verify_verification_code(code or "", verification.code_hash):
        verification.attempts += 1
        if verification.attempts >= verification.max_attempts:
            # Too many failures: burn the code so it is no longer usable.
            verification.verified = True
            verification.verified_at = now
        session.add(verification)
        await session.commit()
        raise UserError(ErrorCode.InvalidInput, "Invalid reset code")

    await password_check(session, new_password)

    user.password = generate_password_hash(new_password)
    user.force_password_change = False
    verification.verified = True
    verification.verified_at = now
    session.add(user)
    session.add(verification)
    await session.commit()
    await session.refresh(user)

    await log_system_change(
        session,
        SystemLogEventCode.PasswordResetCompleted,
        f"Password reset completed for {user.email}",
        request,
        user_id=user.id,
    )
    return user


async def _get_users_groups(
    session: AsyncSession,
    user_id: int,
) -> List[Group]:
    statement = select(GroupAssociation).where(GroupAssociation.user_id == user_id)
    results = await session.exec(statement.order_by(GroupAssociation.group_id.asc()))
    group_list = []
    for ga in results.all():
        statement = select(Group).where(Group.id == ga.group_id)
        group_list.append((await session.exec(statement)).one())
    return group_list


async def get_users_groups(
    session: AsyncSession,
    user_id: int,
) -> List[Group]:
    """
    Return a list of groups that a user belongs to.

    Permission logic:
    - UserReadGroups: Can read any user's groups
    - UserReadGroupsSelf: Can read own groups
    - UserReadGroupsAsGroup: Can read groups of users in shared groups
    """
    session_user_id = get_session_user(session)

    # Check for full permission first
    has_full_perm = False
    try:
        await authorize_database_session(session, PermissionCode.UserReadGroups)
        has_full_perm = True
    except PermissionError:
        pass

    # If not full permission, check for self-read
    if not has_full_perm:
        if user_id == session_user_id:
            try:
                await authorize_database_session(
                    session, PermissionCode.UserReadGroupsSelf
                )
            except PermissionError:
                # Also try group-based permission
                try:
                    await authorize_database_session(
                        session, PermissionCode.UserReadGroupsAsGroup
                    )
                except PermissionError:
                    raise PermissionError(
                        ErrorCode.AccessDenied, "No permission to read user groups"
                    )
        else:
            # Not reading own groups, try group-based permission
            try:
                await authorize_database_session(
                    session, PermissionCode.UserReadGroupsAsGroup
                )
            except PermissionError:
                raise PermissionError(
                    ErrorCode.AccessDenied, "No permission to read user groups"
                )

    return await _get_users_groups(session, user_id)


async def _get_users_group_memberships(
    session: AsyncSession,
    user_id: int,
) -> List[Dict[str, Any]]:
    """
    Internal helper to get a user's group memberships with admin status.
    No permission checking - caller must verify permissions.

    Returns:
        List of dicts with group info and is_group_admin status
    """
    statement = select(GroupAssociation).where(GroupAssociation.user_id == user_id)
    results = await session.exec(statement.order_by(GroupAssociation.group_id.asc()))

    memberships = []
    for ga in results.all():
        group_stmt = select(Group).where(Group.id == ga.group_id)
        group = (await session.exec(group_stmt)).one()
        memberships.append(
            {
                "group_id": group.id,
                "group_name": group.name,
                "group_desc": group.desc,
                "is_group_admin": ga.is_group_admin,
            }
        )

    return memberships


async def get_users_group_memberships(
    session: AsyncSession,
    user_id: int,
) -> List[Dict[str, Any]]:
    """
    Return a list of groups that a user belongs to with their admin status.

    Permission logic:
    - UserReadGroups: Can read any user's groups
    - UserReadGroupsSelf: Can read own groups
    - UserReadGroupsAsGroup: Can read groups of users in shared groups

    Returns:
        List of dicts with group info and is_group_admin status
    """
    session_user_id = get_session_user(session)

    # Check for full permission first
    has_full_perm = False
    try:
        await authorize_database_session(session, PermissionCode.UserReadGroups)
        has_full_perm = True
    except PermissionError:
        pass

    # If not full permission, check for self-read
    if not has_full_perm:
        if user_id == session_user_id:
            try:
                await authorize_database_session(
                    session, PermissionCode.UserReadGroupsSelf
                )
            except PermissionError:
                # Also try group-based permission
                try:
                    await authorize_database_session(
                        session, PermissionCode.UserReadGroupsAsGroup
                    )
                except PermissionError:
                    raise PermissionError(
                        ErrorCode.AccessDenied, "No permission to read user groups"
                    )
        else:
            # Not reading own groups, try group-based permission
            try:
                await authorize_database_session(
                    session, PermissionCode.UserReadGroupsAsGroup
                )
            except PermissionError:
                raise PermissionError(
                    ErrorCode.AccessDenied, "No permission to read user groups"
                )

    return await _get_users_group_memberships(session, user_id)


async def _get_group_permissions(
    session: AsyncSession,
    group_id: int,
) -> List[PermissionCode]:
    """Get list of permission codes for a group."""
    statement = select(GroupPermission).where(GroupPermission.group_id == group_id)
    results = await session.exec(statement)
    return [result.permission_code for result in results.all()]


async def get_group_permissions(
    session: AsyncSession,
    group_id: int,
) -> List[PermissionCode]:
    """
    Get list of permission codes for a group.

    Permission logic:
    - GroupReadPermissions: Can read permissions of any group (super admin)
    - GroupReadPermissionsAsGroup: Can read permissions of groups you're a member of
    """
    can_read_all = False
    can_read_as_group = False
    session_user_id = get_session_user(session)

    try:
        await authorize_database_session(session, PermissionCode.GroupReadPermissions)
        can_read_all = True
    except PermissionError:
        pass

    if not can_read_all:
        try:
            await authorize_database_session(
                session, PermissionCode.GroupReadPermissionsAsGroup
            )
            can_read_as_group = True
        except PermissionError:
            pass

    if not can_read_all and not can_read_as_group:
        raise PermissionError(
            ErrorCode.AccessDenied, "No permission to read group permissions"
        )

    # If using AsGroup permission, verify the user is a member of this group
    if can_read_as_group and not can_read_all:
        if not await _is_user_in_group(session, group_id, session_user_id):
            raise PermissionError(
                ErrorCode.AccessDenied,
                "You must be a member of this group to view its permissions",
            )

    return await _get_group_permissions(session, group_id)


async def _get_users_permissions(
    session: AsyncSession,
    user_id: int,
) -> List[PermissionCode]:
    groups = await _get_users_groups(session, user_id)
    permissions = set()
    for group in groups:
        statement = select(GroupPermission).where(GroupPermission.group_id == group.id)
        results = await session.exec(statement)
        for result in results.all():
            permissions.add(result.permission_code)
    return list(permissions)


async def get_users_permissions(
    session: AsyncSession,
    user_id: int,
) -> List[PermissionCode]:
    """
    Get a list of permission codes for a user given the groups
    they are apart of.

    Permission logic:
    - UserReadPermissions: Can read any user's permissions
    - UserReadPermissionsSelf: Can read own permissions
    - UserReadPermissionsAsGroup: Can read permissions of users in shared groups
    """
    session_user_id = get_session_user(session)

    # Check for full permission first
    has_full_perm = False
    try:
        await authorize_database_session(session, PermissionCode.UserReadPermissions)
        has_full_perm = True
    except PermissionError:
        pass

    # If not full permission, check for self-read
    if not has_full_perm:
        if user_id == session_user_id:
            try:
                await authorize_database_session(
                    session, PermissionCode.UserReadPermissionsSelf
                )
            except PermissionError:
                # Also try group-based permission
                try:
                    await authorize_database_session(
                        session, PermissionCode.UserReadPermissionsAsGroup
                    )
                except PermissionError:
                    raise PermissionError(
                        ErrorCode.AccessDenied, "No permission to read user permissions"
                    )
        else:
            # Not reading own permissions, try group-based permission
            try:
                await authorize_database_session(
                    session, PermissionCode.UserReadPermissionsAsGroup
                )
            except PermissionError:
                raise PermissionError(
                    ErrorCode.AccessDenied, "No permission to read user permissions"
                )

    return await _get_users_permissions(session, user_id)


async def authorize_database_session(
    session: AsyncSession, permission_code: int
) -> None:
    """
    Raises an exception if the database session is not authorized
    for the operation specified by the permission code.

    Fail-closed policy:
    - A session with no bound user (or an explicit ``None`` user) is
      unauthorized and is denied.
    - Only the reserved system principal (id 0) is treated as root. The
      previous magic "id 1 is also root" backdoor has been removed; the real
      first user is a normal super-admin via ``User.is_admin`` (see
      ``register_user``) and passes through the is_admin grant / group perms.
    - The one-time bootstrap grant fires ONLY when the instance is genuinely
      uninitialized (no groups AND no non-system users), so arbitrary users
      can no longer gain root merely because groups are not configured yet.
    """
    # Fail closed: a session with no bound user is unauthorized.
    if not hasattr(session, "__user_id"):
        raise PermissionError(
            ErrorCode.AccessDenied, "Unauthorized: no user bound to session"
        )

    user_id = session.__user_id
    if user_id is None:
        raise PermissionError(
            ErrorCode.AccessDenied, "Unauthorized: no user bound to session"
        )

    # The reserved system principal (id 0) is root.
    if user_id == 0:
        return

    # Honor the super-admin flag from the database (aligns this function with
    # user_has_permission). The first user is bootstrapped with is_admin=True.
    user = (await session.exec(select(User).where(User.id == user_id))).first()
    if user is not None and user.is_admin:
        return

    # One-time bootstrap: only grant ungated access when the instance is truly
    # uninitialized -- no groups AND no real (non-system) users. This closes
    # the fail-open hole where "zero groups" alone granted root to anyone.
    if len(await _get_groups(session)) == 0 and await _real_user_count(session) == 0:
        return

    perms = await _get_users_permissions(session, user_id)
    if permission_code not in perms:
        raise PermissionError(ErrorCode.AccessDenied, "Access Denied!!")


async def user_has_permission(
    session: AsyncSession,
    user_id: int,
    permission_code: PermissionCode,
) -> bool:
    """
    Check if a user has a specific permission.

    This checks the user's group memberships and their associated permissions.
    Also handles special cases like the system user (id 0) and users with is_admin flag.

    Args:
        session: Database session
        user_id: User ID to check permissions for
        permission_code: The permission code to check

    Returns:
        True if user has the permission, False otherwise
    """
    # System user always has all permissions
    if user_id == 0:
        return True

    # Check if user has is_admin flag
    from txwtf.core.model import User

    stmt = select(User).where(User.id == user_id)
    result = await session.exec(stmt)
    user = result.first()
    if user and user.is_admin:
        return True

    # One-time bootstrap: grant all permissions only while the instance is
    # genuinely uninitialized (no groups AND no non-system users). Previously
    # this granted whenever no groups existed, letting any user act as root
    # before groups were configured.
    if len(await _get_groups(session)) == 0 and await _real_user_count(session) == 0:
        return True

    # Get user's permissions from their groups
    perms = await _get_users_permissions(session, user_id)
    return permission_code in perms


async def _add_group_permission(
    session: AsyncSession,
    group_id: int,
    permission_codes: List[PermissionCode],
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> List[GroupPermission]:
    if not await _has_group(session, group_id=group_id):
        raise PermissionError(
            ErrorCode.InvalidGroup, "Group {} doesn't exist".format(group_id)
        )

    # Read the group's existing permission codes in a single query.
    #
    # This used to run one SELECT per code inside the loop below. Creating the
    # admin group grants every member of PermissionGroups.admin -- 362 codes --
    # so it cost 362 sequential round trips, and the default user group another
    # 140. That made it the single largest cost in application startup, and
    # because every test builds an app it dominated the test suite too
    # (~1.1s per test, measured).
    statement = select(GroupPermission.permission_code).where(
        GroupPermission.group_id == group_id
    )
    results = await session.exec(statement)
    existing_codes = set(results.all())

    gps = []
    for permission_code in permission_codes:
        # Cast to int for PostgreSQL compatibility
        perm_code_int = int(permission_code)
        # see if there is already one to avoid duplicates
        if perm_code_int in existing_codes:
            raise PermissionError(
                ErrorCode.PermissionAlreadySet,
                "Permission {} for group {} already set".format(
                    permission_code, group_id
                ),
            )

        gp = GroupPermission(group_id=group_id, permission_code=perm_code_int)
        session.add(gp)
        # Track codes added in this call as well. The per-code SELECT used to
        # autoflush the pending adds, so a code repeated within
        # permission_codes was caught on the next iteration; keep that.
        existing_codes.add(perm_code_int)
        gps.append(gp)

    # Commit the new permissions
    await session.commit()

    # Convert permission codes to names for readable logging
    perm_names = [
        PermissionCode(p).name if isinstance(p, int) else p.name
        for p in permission_codes
    ]
    await log_system_change(
        session,
        SystemLogEventCode.GroupAddPermission,
        "adding permission {} to group {}".format(perm_names, group_id),
        request,
        cur_time,
    )

    # Return the gps list as-is - no refresh needed since we have all the data
    # The objects may be detached from the session after commit, but callers
    # typically don't need to access db-generated fields from these
    return gps


async def add_group_permission(
    session: AsyncSession,
    group_id: int,
    permission_codes: List[PermissionCode],
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> List[GroupPermission]:
    """
    Add a permission code to a group. This allows a simple
    way to authorize functionality that changes the database
    and restrict it to certain users based on what groups they're
    in.
    """
    await authorize_database_session(session, PermissionCode.GroupAddPermission)

    return await _add_group_permission(
        session, group_id, permission_codes, request, cur_time
    )


async def remove_group_permission(
    session: AsyncSession,
    group_id: int,
    permission_codes: List[PermissionCode],
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> None:
    """
    Removes a permission code associated with a group.
    """
    await authorize_database_session(session, PermissionCode.GroupRemovePermission)

    if not await has_group(session, group_id=group_id):
        raise PermissionError(
            ErrorCode.InvalidGroup, "Group {} doesn't exist".format(group_id)
        )

    for permission_code in permission_codes:
        # Cast to int for PostgreSQL compatibility
        perm_code_int = int(permission_code)
        # find the record
        statement = (
            select(GroupPermission)
            .where(GroupPermission.group_id == group_id)
            .where(GroupPermission.permission_code == perm_code_int)
        )
        results = await session.exec(statement)
        gp = None
        try:
            gp = results.one()
        except NoResultFound:
            pass
        if gp is None:
            raise PermissionError(
                ErrorCode.PermissionNotSet,
                "Permission {} for group {} not set".format(permission_code, group_id),
            )

        await session.delete(gp)
    await session.commit()

    await log_system_change(
        session,
        SystemLogEventCode.GroupRemovePermission,
        "removing permission {} from group {}".format(permission_codes, group_id),
        request,
        cur_time,
    )


async def get_groups_users(
    session: AsyncSession,
    group_id: int,
) -> List[int]:
    """
    Return a list of user_ids that belong to the specified group.

    Permission logic:
    - GroupReadUsers: Can read users from any group (super admin)
    - GroupReadUsersAsGroup: Can read users from groups you're a member of
    """
    can_read_all = False
    can_read_as_group = False
    session_user_id = get_session_user(session)

    try:
        await authorize_database_session(session, PermissionCode.GroupReadUsers)
        can_read_all = True
    except PermissionError:
        pass

    if not can_read_all:
        try:
            await authorize_database_session(
                session, PermissionCode.GroupReadUsersAsGroup
            )
            can_read_as_group = True
        except PermissionError:
            pass

    if not can_read_all and not can_read_as_group:
        raise PermissionError(
            ErrorCode.AccessDenied, "No permission to read group users"
        )

    # If using AsGroup permission, verify the user is a member of this group
    if can_read_as_group and not can_read_all:
        if not await _is_user_in_group(session, group_id, session_user_id):
            raise PermissionError(
                ErrorCode.AccessDenied,
                "You must be a member of this group to view its users",
            )

    statement = select(GroupAssociation).where(GroupAssociation.group_id == group_id)
    results = await session.exec(statement.order_by(GroupAssociation.user_id.asc()))

    return [ga.user_id for ga in results.all()]


async def get_groups_members(
    session: AsyncSession,
    group_id: int,
) -> List[Dict[str, Any]]:
    """
    Return a list of group members with their user info and is_group_admin status.

    Permission logic:
    - GroupReadUsers: Can read users from any group (super admin)
    - GroupReadUsersAsGroup: Can read users from groups you're a member of

    Returns:
        List of dicts with keys: user_id, username, name, email, avatar_url, is_group_admin
    """
    can_read_all = False
    can_read_as_group = False
    session_user_id = get_session_user(session)

    try:
        await authorize_database_session(session, PermissionCode.GroupReadUsers)
        can_read_all = True
    except PermissionError:
        pass

    if not can_read_all:
        try:
            await authorize_database_session(
                session, PermissionCode.GroupReadUsersAsGroup
            )
            can_read_as_group = True
        except PermissionError:
            pass

    if not can_read_all and not can_read_as_group:
        raise PermissionError(
            ErrorCode.AccessDenied, "No permission to read group users"
        )

    # If using AsGroup permission, verify the user is a member of this group
    if can_read_as_group and not can_read_all:
        if not await _is_user_in_group(session, group_id, session_user_id):
            raise PermissionError(
                ErrorCode.AccessDenied,
                "You must be a member of this group to view its members",
            )

    statement = select(GroupAssociation).where(GroupAssociation.group_id == group_id)
    results = await session.exec(statement.order_by(GroupAssociation.user_id.asc()))

    members = []
    for ga in results.all():
        user_stmt = select(User).where(User.id == ga.user_id)
        user_result = await session.exec(user_stmt)
        try:
            user = user_result.one()
            members.append(
                {
                    "user_id": user.id,
                    "username": user.username,
                    "name": user.name,
                    "email": user.email,
                    "avatar_url": user.avatar_url,
                    "is_group_admin": ga.is_group_admin,
                }
            )
        except NoResultFound:
            pass

    return members


def get_permission_codes() -> Dict[str, int]:
    """
    Returns a dict of permission names and codes
    """
    ret = {}
    for code in PermissionCode:
        ret[code.name] = code.value
    return ret


async def get_default_user_group(
    session: AsyncSession, default: Optional[Any] = DEFAULT_USER_GROUP
):
    """
    Returns the name of the default user group that users are
    added to when first registered.
    """
    return await get_setting(session, "groups", "default_group", default=default)


async def get_default_user_group_description(
    session: AsyncSession, default: Optional[Any] = DEFAULT_USER_GROUP_DESCRIPTION
):
    """
    Returns the name of the default user group that users are
    added to when first registered.
    """
    return await get_setting(session, "groups", "default_description", default=default)


async def set_default_user_group(
    session: AsyncSession, group_name: str, do_commit: bool = True
):
    """
    Sets the name of the default user group.
    """
    await authorize_database_session(session, PermissionCode.SiteDefaultUserGroupSet)
    return await set_setting(
        session, "groups", "default_group", group_name, do_commit=do_commit
    )


async def set_default_user_group_description(
    session: AsyncSession, description: str, do_commit: bool = True
):
    """
    Sets the description of the default user group.
    """
    await authorize_database_session(
        session, PermissionCode.SiteDefaultUserGroupDescSet
    )
    return await set_setting(
        session, "groups", "default_description", description, do_commit=do_commit
    )


async def set_email_validate_deliverability_enabled(
    session: AsyncSession, enabled: int, do_commit: bool = True
):
    """
    Set whether email deliverability validation is enabled.
    """
    await authorize_database_session(
        session, PermissionCode.SiteEmailValidateDeliverabilitySet
    )
    return await set_setting(
        session, "email_validate_deliv_enabled", enabled, do_commit=do_commit
    )


async def get_site_setting(session: AsyncSession, *args, default: Optional[Any] = None):
    """
    Get a site setting with permission check.
    This is a permissioned wrapper around get_setting.
    """
    await authorize_database_session(session, PermissionCode.SiteSettingGet)
    return await get_setting(session, *args, default=default)


async def set_site_setting(session: AsyncSession, *args, do_commit: bool = True):
    """
    Set a site setting with permission check.
    This is a permissioned wrapper around set_setting.
    """
    await authorize_database_session(session, PermissionCode.SiteSettingSet)
    return await set_setting(session, *args, do_commit=do_commit)


async def get_default_admin_group(
    session: AsyncSession, default: Optional[Any] = DEFAULT_ADMIN_GROUP
):
    """
    Returns the name of the default admin group that the first user
    is added to when registered.
    """
    return await get_setting(session, "groups", "default_admin_group", default=default)


async def set_default_admin_group(
    session: AsyncSession, group_name: str, do_commit: bool = True
):
    """
    Sets the name of the default admin group.
    """
    await authorize_database_session(session, PermissionCode.SiteAdminGroupSet)
    return await set_setting(
        session, "groups", "default_admin_group", group_name, do_commit=do_commit
    )


async def get_default_admin_group_description(
    session: AsyncSession, default: Optional[Any] = DEFAULT_ADMIN_GROUP_DESCRIPTION
):
    """
    Returns the description of the default admin group.
    """
    return await get_setting(
        session, "groups", "default_admin_description", default=default
    )


async def set_default_admin_group_description(
    session: AsyncSession, description: str, do_commit: bool = True
):
    """
    Sets the description of the default admin group.
    """
    await authorize_database_session(session, PermissionCode.SiteAdminGroupDescSet)
    return await set_setting(
        session, "groups", "default_admin_description", description, do_commit=do_commit
    )


async def get_or_create_admin_group(
    session: AsyncSession,
    request: Optional[Any] = None,
    cur_time: Optional[datetime] = None,
) -> Group:
    """
    Gets or creates the default admin group with all admin permissions.
    """
    admin_group_name = await get_default_admin_group(session)
    admin_group_desc = await get_default_admin_group_description(session)

    if not await _has_group(session, group_name=admin_group_name):
        # Create the admin group
        group = await create_system_object(
            session,
            Group,
            name=admin_group_name,
            desc=admin_group_desc,
            creator_user_id=0,  # system created
        )
        await session.refresh(group)

        # Add all admin permissions to the group
        await _add_group_permission(
            session, group.id, list(PermissionGroups.admin), request, cur_time
        )

        await log_system_change(
            session,
            SystemLogEventCode.GroupCreate,
            "creating default admin group {} [{}]".format(group.name, group.id),
            request,
            cur_time,
        )
    else:
        group = await get_group(session, group_name=admin_group_name)

        # Ensure all expected admin permissions are present (for upgrades).
        # PermissionGroups.admin is computed from the current PermissionCode
        # enum, so adding new perm codes auto-extends the admin group.
        existing_perms = await _get_group_permissions(session, group.id)
        missing_perms = [p for p in PermissionGroups.admin if p not in existing_perms]
        if missing_perms:
            await _add_group_permission(
                session, group.id, missing_perms, request, cur_time
            )
            await log_system_change(
                session,
                SystemLogEventCode.GroupAddPermission,
                "added {} missing permissions to default admin group {} [{}]".format(
                    len(missing_perms), group.name, group.id
                ),
                request,
                cur_time,
            )

    return group


#
# ***** experimental ******
#
# from sqlmodel.ext.asyncio.session import AsyncSession
# from typing import Optional, Any, List, Type, Union, Dict, Tuple
# from datetime import datetime, timedelta
# from pydantic import EmailStr
# from txwtf.core.model import (
#     SystemObject, GlobalSettings, User, Group, GroupAssociation,
#     GroupPermission, AuthorizedSession
# )
# from txwtf.core.codes import PermissionCode

# # Constants (assumed to be defined elsewhere)
# SITE_LOGO = "default_logo.png"
# AVATAR = "default_avatar.png"
# CARD_IMAGE = "default_card.png"
# HEADER_IMAGE = "default_header.png"
# PASSWORD_SPECIAL_SYMBOLS = "!@#$%^&*"
# PASSWORD_MINIMUM_LENGTH = 8
# PASSWORD_MAXIMUM_LENGTH = 64
# PASSWORD_SPECIAL_SYMBOLS_ENABLED = 1
# PASSWORD_MINIMUM_LENGTH_ENABLED = 1
# PASSWORD_MAXIMUM_LENGTH_ENABLED = 1
# PASSWORD_DIGIT_ENABLED = 1
# PASSWORD_UPPER_ENABLED = 1
# PASSWORD_LOWER_ENABLED = 1
# EMAIL_VALIDATE_DELIVERABILITY_ENABLED = 1
# DEFAULT_USER_GROUP = "users"
# DEFAULT_USER_GROUP_DESCRIPTION = "Default group for new users"

# class Settings:
#     def __init__(self, session: AsyncSession):
#         self.session = session

#     async def get_setting_record(self, *args, parent_id: Optional[int] = None, create: Optional[bool] = False, default: Optional[Any] = None, now: Optional[datetime] = None) -> GlobalSettings:
#         return await get_setting_record(self.session, *args, parent_id=parent_id, create=create, default=default, now=now)

#     async def has_setting(self, *args, parent_id: Optional[int] = None) -> bool:
#         return await has_setting(self.session, *args, parent_id=parent_id)

#     async def list_setting(self, *args, parent_id: Optional[int] = None) -> List[str]:
#         return await list_setting(self.session, *args, parent_id=parent_id)

#     async def set_setting(self, *args, parent_id: Optional[int] = None, now: Optional[datetime] = None, do_commit: Optional[bool] = True) -> GlobalSettings:
#         return await set_setting(self.session, *args, parent_id=parent_id, now=now, do_commit=do_commit)

#     async def get_setting(self, *args, default: Optional[Any] = None, parent_id: Optional[int] = None) -> str:
#         return await get_setting(self.session, *args, default=default, parent_id=parent_id)

#     async def get_site_logo(self, default: Optional[Any] = SITE_LOGO) -> str:
#         return await get_site_logo(self.session, default=default)

#     async def get_default_avatar(self, default: Optional[Any] = AVATAR) -> str:
#         return await get_default_avatar(self.session, default=default)

#     async def get_default_card_image(self, default: Optional[Any] = CARD_IMAGE) -> str:
#         return await get_default_card_image(self.session, default=default)

#     async def get_default_header_image(self, default: Optional[Any] = HEADER_IMAGE) -> str:
#         return await get_default_header_image(self.session, default=default)

#     async def get_password_special_symbols(self, default: Optional[Any] = PASSWORD_SPECIAL_SYMBOLS) -> str:
#         return await get_password_special_symbols(self.session, default=default)

#     async def get_password_min_length(self, default: Optional[Any] = PASSWORD_MINIMUM_LENGTH) -> int:
#         return await get_password_min_length(self.session, default=default)

#     async def get_password_max_length(self, default: Optional[Any] = PASSWORD_MAXIMUM_LENGTH) -> int:
#         return await get_password_max_length(self.session, default=default)

#     async def get_password_special_symbols_enabled(self, default: Optional[Any] = PASSWORD_SPECIAL_SYMBOLS_ENABLED) -> int:
#         return await get_password_special_symbols_enabled(self.session, default=default)

#     async def get_password_min_length_enabled(self, default: Optional[Any] = PASSWORD_MINIMUM_LENGTH_ENABLED) -> int:
#         return await get_password_min_length_enabled(self.session, default=default)

#     async def get_password_max_length_enabled(self, default: Optional[Any] = PASSWORD_MAXIMUM_LENGTH_ENABLED) -> int:
#         return await get_password_max_length_enabled(self.session, default=default)

#     async def get_password_digit_enabled(self, default: Optional[Any] = PASSWORD_DIGIT_ENABLED) -> int:
#         return await get_password_digit_enabled(self.session, default=default)

#     async def get_password_upper_enabled(self, default: Optional[Any] = PASSWORD_UPPER_ENABLED) -> int:
#         return await get_password_upper_enabled(self.session, default=default)

#     async def get_password_lower_enabled(self, default: Optional[Any] = PASSWORD_LOWER_ENABLED) -> int:
#         return await get_password_lower_enabled(self.session, default=default)

#     async def get_email_validate_deliverability_enabled(self, default: Optional[Any] = EMAIL_VALIDATE_DELIVERABILITY_ENABLED) -> int:
#         return await get_email_validate_deliverability_enabled(self.session, default=default)

#     async def get_default_user_group(self, default: Optional[Any] = DEFAULT_USER_GROUP) -> str:
#         return await get_default_user_group(self.session, default=default)

#     async def get_default_user_group_description(self, default: Optional[Any] = DEFAULT_USER_GROUP_DESCRIPTION) -> str:
#         return await get_default_user_group_description(self.session, default=default)


# class Groups:
#     def __init__(self, session: AsyncSession):
#         self.session = session

#     async def get_groups(self) -> List[Group]:
#         return await get_groups(self.session)

#     async def _get_groups(self) -> List[Group]:
#         return await _get_groups(self.session)

#     async def get_group(self, group_id: Optional[int] = None, group_name: Optional[str] = None) -> Union[Group, List[Group]]:
#         return await get_group(self.session, group_id=group_id, group_name=group_name)

#     async def has_group(self, group_id: Optional[int] = None, group_name: Optional[str] = None) -> bool:
#         return await has_group(self.session, group_id=group_id, group_name=group_name)

#     async def _has_group(self, group_id: Optional[int] = None, group_name: Optional[str] = None) -> bool:
#         return await _has_group(self.session, group_id=group_id, group_name=group_name)

#     async def create_group(self, name: str, desc: Optional[str] = None, permissions: List[PermissionCode] = [], add_creator_to_group: bool = False, request: Optional[Any] = None, cur_time: Optional[datetime] = None) -> Group:
#         return await create_group(self.session, name, desc=desc, permissions=permissions, add_creator_to_group=add_creator_to_group, request=request, cur_time=cur_time)

#     async def remove_group(self, name: str, request: Optional[Any] = None, cur_time: Optional[datetime] = None) -> None:
#         return await remove_group(self.session, name, request=request, cur_time=cur_time)

#     async def get_group_description(self, name: str) -> str:
#         return await get_group_description(self.session, name)

#     async def set_group_description(self, name: str, desc: str, request: Optional[Any] = None, cur_time: Optional[datetime] = None) -> Group:
#         return await set_group_description(self.session, name, desc, request=request, cur_time=cur_time)

#     async def is_user_in_group(self, group_id: int, user_id: int) -> bool:
#         return await is_user_in_group(self.session, group_id, user_id)

#     async def _is_user_in_group(self, group_id: int, user_id: int) -> bool:
#         return await _is_user_in_group(self.session, group_id, user_id)

#     async def add_user_to_group(self, group_id: int, user_id: int, request: Optional[Any] = None, cur_time: Optional[datetime] = None) -> GroupAssociation:
#         return await add_user_to_group(self.session, group_id, user_id, request=request, cur_time=cur_time)

#     async def _add_user_to_group(self, group_id: int, user_id: int, request: Optional[Any] = None, cur_time: Optional[datetime] = None) -> GroupAssociation:
#         return await _add_user_to_group(self.session, group_id, user_id, request=request, cur_time=cur_time)

#     async def remove_user_from_group(self, group_id: int, user_id: int, request: Optional[Any] = None, cur_time: Optional[datetime] = None) -> None:
#         return await remove_user_from_group(self.session, group_id, user_id, request=request, cur_time=cur_time)

#     async def add_group_permission(self, group_id: int, permission_codes: List[PermissionCode], request: Optional[Any] = None, cur_time: Optional[datetime] = None) -> List[GroupPermission]:
#         return await add_group_permission(self.session, group_id, permission_codes, request=request, cur_time=cur_time)

#     async def _add_group_permission(self, group_id: int, permission_codes: List[PermissionCode], request: Optional[Any] = None, cur_time: Optional[datetime] = None) -> List[GroupPermission]:
#         return await _add_group_permission(self.session, group_id, permission_codes, request=request, cur_time=cur_time)

#     async def remove_group_permission(self, group_id: int, permission_codes: List[PermissionCode], request: Optional[Any] = None, cur_time: Optional[datetime] = None) -> None:
#         return await remove_group_permission(self.session, group_id, permission_codes, request=request, cur_time=cur_time)

#     async def get_groups_users(self, group_id: int) -> List[int]:
#         return await get_groups_users(self.session, group_id)

#     async def get_default_group(self, request: Optional[Any] = None, cur_time: Optional[datetime] = None) -> Group:
#         return await get_default_group(self.session, request=request, cur_time=cur_time)


# class Users:
#     def __init__(self, session: AsyncSession):
#         self.session = session

#     async def get_user(self, user_id: Optional[int] = None, username: Optional[str] = None, filter_password: bool = False) -> Union[User, List[User]]:
#         return await get_user(self.session, user_id=user_id, username=username, filter_password=filter_password)

#     async def register_user(self, username: str, password: str, verify_password: str, name: str, email: EmailStr, request: Optional[Any] = None, cur_time: Optional[datetime] = None, add_user_to_default_group: bool = False) -> User:
#         return await register_user(self.session, username, password, verify_password, name, email, request=request, cur_time=cur_time, add_user_to_default_group=add_user_to_default_group)

#     async def execute_login(self, username: str, password: str, jwt_secret: str, jwt_algorithm: str, request: Optional[Any] = None, expire_delta: timedelta = timedelta(hours=1), cur_time: Optional[datetime] = None) -> Tuple[User, Dict[str, Any]]:
#         return await execute_login(self.session, username, password, jwt_secret, jwt_algorithm, request=request, expire_delta=expire_delta, cur_time=cur_time)

#     async def execute_logout(self, session_uuid: str, jwt_secret: str, current_user: User, request: Optional[Any] = None, cur_time: Optional[datetime] = None) -> None:
#         return await execute_logout(self.session, session_uuid, jwt_secret, current_user, request=request, cur_time=cur_time)

#     async def password_check(self, passwd: str) -> None:
#         return await password_check(self.session, passwd)

#     async def get_users_groups(self, user_id: int) -> List[Group]:
#         return await get_users_groups(self.session, user_id)

#     async def _get_users_groups(self, user_id: int) -> List[Group]:
#         return await _get_users_groups(self.session, user_id)

#     async def get_users_permissions(self, user_id: int) -> List[PermissionCode]:
#         return await get_users_permissions(self.session, user_id)

#     async def _get_users_permissions(self, user_id: int) -> List[PermissionCode]:
#         return await _get_users_permissions(self.session, user_id)


async def initialize_system(
    engine,
    root_username: str = "root",
    root_password: str = None,
    root_email: str = "root@example.com",
    root_name: str = "Root Administrator",
    skip_root_user: bool = False,
) -> dict:
    """
    Initialize the database with a good initial state.

    This creates:
    1. Database schema (all tables)
    2. System user (id=0) for foreign key constraints
    3. Default user group with standard permissions
    4. Admin group with all admin permissions
    5. Root admin user (optional, added to admin group)

    Args:
        engine: SQLAlchemy async engine
        root_username: Username for the root admin user
        root_password: Password for the root admin user (required if not skip_root_user)
        root_email: Email for the root admin user
        root_name: Display name for the root admin user
        skip_root_user: If True, skip creating the root user

    Returns:
        dict with initialization results
    """
    from txwtf.core.db import init_db, ensure_system_user, get_session, SYSTEM_USER_ID

    results = {
        "tables_created": False,
        "system_user_created": False,
        "default_group_created": False,
        "admin_group_created": False,
        "root_user_created": False,
        "root_user_id": None,
        "errors": [],
    }

    # Step 1: Create database schema
    try:
        await init_db(engine)
        results["tables_created"] = True
        logger.info("Database schema created successfully")
    except Exception as e:
        error_msg = f"Failed to create database schema: {e}"
        results["errors"].append(error_msg)
        logger.error(error_msg)
        return results

    # Step 2: Create system user
    try:
        await ensure_system_user(engine)
        results["system_user_created"] = True
        logger.info("System user ensured")
    except Exception as e:
        error_msg = f"Failed to create system user: {e}"
        results["errors"].append(error_msg)
        logger.error(error_msg)

    # Step 3: Create default user group
    try:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            default_group = await get_default_group(session)
            results["default_group_created"] = True
            logger.info(f"Default user group '{default_group.name}' created/verified")
    except Exception as e:
        error_msg = f"Failed to create default user group: {e}"
        results["errors"].append(error_msg)
        logger.error(error_msg)

    # Step 4: Create admin group
    try:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            admin_group = await get_or_create_admin_group(session)
            results["admin_group_created"] = True
            logger.info(f"Admin group '{admin_group.name}' created/verified")
    except Exception as e:
        error_msg = f"Failed to create admin group: {e}"
        results["errors"].append(error_msg)
        logger.error(error_msg)

    # Step 5: Create root admin user (optional)
    if not skip_root_user:
        if not root_password:
            error_msg = "Root password is required when creating root user"
            results["errors"].append(error_msg)
            logger.error(error_msg)
        else:
            try:
                # Disable email validation for system initialization
                async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                    await set_setting(session, "email_validate_deliv_enabled", 0)

                async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                    root_user = await register_user(
                        session,
                        username=root_username,
                        password=root_password,
                        verify_password=root_password,
                        name=root_name,
                        email=root_email,
                        add_user_to_default_group=True,
                    )
                    results["root_user_created"] = True
                    results["root_user_id"] = root_user.id
                    logger.info(
                        f"Root user '{root_username}' created (id={root_user.id})"
                    )

                # Set root user as admin
                async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                    from sqlmodel import select
                    from txwtf.core.model import User

                    result = await session.exec(
                        select(User).where(User.id == results["root_user_id"])
                    )
                    root_user = result.one()
                    root_user.is_admin = True
                    session.add(root_user)
                    await session.commit()
                    logger.info(f"Root user marked as admin")

                # Add root user to admin group
                async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                    admin_group = await get_or_create_admin_group(session)
                    try:
                        await add_user_to_group(
                            session, admin_group.id, results["root_user_id"]
                        )
                        logger.info(
                            f"Root user added to admin group '{admin_group.name}'"
                        )
                    except GroupError as e:
                        # User might already be in group
                        logger.debug(f"Could not add root user to admin group: {e}")

            except RegistrationError as e:
                if e._code == ErrorCode.UsernameExists:
                    logger.info(f"Root user '{root_username}' already exists")
                    results["root_user_created"] = False
                elif e._code == ErrorCode.EmailExists:
                    logger.info(f"Root user email '{root_email}' already exists")
                    results["root_user_created"] = False
                else:
                    error_msg = f"Failed to create root user: {e}"
                    results["errors"].append(error_msg)
                    logger.error(error_msg)
            except Exception as e:
                error_msg = f"Failed to create root user: {e}"
                results["errors"].append(error_msg)
                logger.error(error_msg)

    # Step 6: Create default global avatar file
    try:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            avatar_result = await create_default_global_avatar(session, engine)
            results["default_avatar_created"] = avatar_result.get("created", False)
            results["default_avatar_file_id"] = avatar_result.get("file_id")
            if avatar_result.get("created"):
                logger.info(
                    f"Default global avatar created (file_id={avatar_result.get('file_id')})"
                )
            elif avatar_result.get("exists"):
                logger.info(
                    f"Default global avatar already exists (file_id={avatar_result.get('file_id')})"
                )
    except Exception as e:
        error_msg = f"Failed to create default global avatar: {e}"
        results["errors"].append(error_msg)
        logger.error(error_msg)

    return results


async def create_default_global_avatar(
    session: AsyncSession,
    engine=None,
) -> dict:
    """
    Create a default global avatar file from the atxcf logo.

    This creates a UserFile record marked as global that can be used as the default
    avatar for all users.

    Returns:
        dict with creation results (created, exists, file_id)
    """
    import os
    import hashlib
    from txwtf.core.model import UserFile

    result = {
        "created": False,
        "exists": False,
        "file_id": None,
    }

    # Check if we already have a default avatar/site logo configured
    existing_file_id = await get_site_logo_file_id(session, default=None)
    if not existing_file_id:
        try:
            legacy_file_id = await get_setting(
                session, "default_avatar_file_id", default=None
            )
        except SettingsError as exc:
            if exc._code != ErrorCode.SettingDoesntExist:
                raise
            legacy_file_id = None
        if legacy_file_id:
            existing_file_id = legacy_file_id

    if existing_file_id:
        try:
            stmt = select(UserFile).where(
                UserFile.id == int(existing_file_id),
                UserFile.deleted == False,
            )
            existing_result = await session.exec(stmt)
            existing_file = existing_result.first()
            if existing_file:
                result["exists"] = True
                result["file_id"] = existing_file.id
                return result
        except (ValueError, TypeError):
            pass

    # Find the logo file
    from pathlib import Path

    package_root = Path(__file__).resolve().parent.parent
    assets_dir = package_root / "assets"
    logo_candidates = [
        assets_dir / "img" / "atxcf_logo_small.jpg",
        assets_dir / "img" / "cropped-atxcf_logo_small-32x32.jpg",
        assets_dir / "img" / "20200126_atxcf_bg_sq-1.png",
    ]

    logo_path = None
    for candidate in logo_candidates:
        if candidate.exists():
            logo_path = candidate
            break

    if logo_path is None:
        logger.warning("Could not find default logo file for global avatar")
        return result

    logo_path_str = str(logo_path)

    # Get file info
    logo_bytes = logo_path.read_bytes()
    file_size = len(logo_bytes)
    file_name = os.path.basename(logo_path_str)
    checksum = hashlib.sha256(logo_bytes).hexdigest()

    # Determine mime type
    if logo_path_str.endswith(".jpg") or logo_path_str.endswith(".jpeg"):
        mime_type = "image/jpeg"
    elif logo_path_str.endswith(".png"):
        mime_type = "image/png"
    else:
        mime_type = "application/octet-stream"

    # Create storage key
    from datetime import datetime

    file_hash = hashlib.sha256(
        f"global_avatar_{datetime.utcnow().isoformat()}".encode()
    ).hexdigest()[:16]
    file_ext = os.path.splitext(logo_path_str)[1]
    storage_key = f"global/default_avatar_{file_hash}{file_ext}"

    # Copy the file under the filesystem storage backend's base path, which is
    # where the API serves `storage_key` from (TXWTF_STORAGE_PATH). It used to
    # be <cwd>/uploads unconditionally: under docker compose that is
    # /app/uploads, outside the persisted /app/data/uploads volume the API
    # reads. <cwd>/uploads remains the fallback when TXWTF_STORAGE_PATH is unset.
    from decouple import config  # as the API reads it (environment, then .env)

    storage_base = config("TXWTF_STORAGE_PATH", default="") or os.path.join(
        os.getcwd(), "uploads"
    )
    uploads_dir = os.path.join(storage_base, "global")
    os.makedirs(uploads_dir, exist_ok=True)
    dest_path = os.path.join(uploads_dir, f"default_avatar_{file_hash}{file_ext}")

    with open(dest_path, "wb") as dest_file:
        dest_file.write(logo_bytes)

    # Create UserFile record (owned by system user, id=0)
    user_file = UserFile(
        user_id=0,  # System user
        original_name=file_name,
        storage_key=storage_key,
        mime_type=mime_type,
        file_size=file_size,
        checksum_sha256=checksum,
        cached_url=f"/uploads/{storage_key}",
        is_global=True,
        description="Default global avatar",
        alt_text="Default avatar",
    )

    session.add(user_file)
    await session.commit()
    await session.refresh(user_file)

    # Save the file ID as the canonical site logo; keep legacy setting for backwards compatibility
    await set_site_logo_file_id(session, user_file.id)
    try:
        await set_setting(session, "default_avatar_file_id", str(user_file.id))
    except SettingsError as exc:
        logger.debug("Legacy default_avatar_file_id setting update skipped: %s", exc)

    result["created"] = True
    result["file_id"] = user_file.id

    return result


# class Sessions:
#     def __init__(self, session: AsyncSession):
#         self.session = session

#     async def authorized_session_launch(self, user_id: int, jwt_secret: str, jwt_algorithm: str, request: Optional[Any] = None, expire_delta: Optional[timedelta] = None, cur_time: Optional[datetime] = None) -> Dict[str, Any]:
#         return await authorized_session_launch(self.session, user_id, jwt_secret, jwt_algorithm, request=request, expire_delta=expire_delta, cur_time=cur_time)

#     async def authorized_sessions(self, user_id: Optional[int] = None, verified_only: Optional[bool] = False, jwt_secret: Optional[str] = None) -> List[AuthorizedSession]:
#         return await authorized_sessions(self.session, user_id=user_id, verified_only=verified_only, jwt_secret=jwt_secret)

#     async def authorized_session_verify(self, session_uuid: str, jwt_secret: str) -> None:
#         return await authorized_session_verify(self.session, session_uuid, jwt_secret)

#     async def authorized_session_deactivate(self, session_uuid: str, request: Optional[Any] = None, cur_time: Optional[datetime] = None) -> None:
#         return await authorized_session_deactivate(self.session, session_uuid, request=request, cur_time=cur_time)


# class Core:
#     def __init__(self, session: AsyncSession):
#         self.session = session
#         self.settings = Settings(session)
#         self.groups = Groups(session)
#         self.users = Users(session)
#         self.sessions = Sessions(session)

#     async def create_system_object(self, obj_type: Type[SystemObject], **kwargs) -> SystemObject:
#         return await create_system_object(self.session, obj_type, **kwargs)

#     async def log_system_change(self, event_code: int, event_desc: str, request: Optional[Any] = None, cur_time: Optional[datetime] = None, user_id: Optional[int] = None) -> None:
#         return await log_system_change(self.session, event_code, event_desc, request=request, cur_time=cur_time, user_id=user_id)

#     async def authorize_database_session(self, permission_code: int) -> None:
#         return await authorize_database_session(self.session, permission_code)
