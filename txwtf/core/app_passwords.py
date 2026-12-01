"""App passwords: passwords a user issues to one kind of outside client.

The first and only scope is ``nmdc``. A vanilla NMDC client (DC++, AirDC++,
ncdc) can send a nick and a password and nothing else, so a sublevels hub logs
it in with the TX.WTF username and an app password the user made for "NMDC
hubs" (cy-pca/sublevels docs/IDENTITY.md 3.3, T2). It is never the account's
own password, so a client that keeps it in its favorites file holds something
that opens only the hub, and the user can revoke it without touching anything
else.

The secret is generated here and returned once. Its first ``PUBLIC_ID_LENGTH``
characters are the row's ``public_id``, so a check finds the one candidate row
by index and runs exactly one werkzeug hash: the cost doesn't grow with how
many passwords the account has, and an unknown user, an unknown id and a wrong
secret all pay that one hash (against a decoy where there is no row), so the
time taken doesn't tell a caller which usernames exist.

Revocation reaches an embedded hub through in-process listeners
(:func:`add_revocation_listener`): revoking a password, or disabling its
account, calls them with the account and the passwords that stopped working,
so the hub can close the NMDC logins that used them. An external hub can't be
called back; it checks again every few minutes (IDENTITY.md 3.3).
"""

import inspect
import logging
import secrets
import string
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable, List, Optional, Tuple, Union

import anyio
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession
from werkzeug.security import check_password_hash, generate_password_hash

from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.model import AppPassword, Group, GroupAssociation, User

logger = logging.getLogger(__name__)

#: Scopes an app password can be made for.
SCOPES = frozenset({"nmdc"})

#: Most live (unrevoked) app passwords one account may hold.
MAX_PER_USER = 25

NAME_MAX_LENGTH = 128

# Letters and digits only: NMDC gives ``$`` and ``|`` meaning on the wire, and a
# client's favorites file or a settings dialog shouldn't have to escape
# anything else either.
_ALPHABET = string.ascii_letters + string.digits
PUBLIC_ID_LENGTH = 10
SECRET_LENGTH = 32  # ~190 bits on top of the public id
PASSWORD_LENGTH = PUBLIC_ID_LENGTH + SECRET_LENGTH


class AppPasswordError(Exception):
    """A request the caller can fix; ``status_code`` is the HTTP answer."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class AppPasswordAccount:
    """The account an app password logged in, as :func:`check_app_password` returns it."""

    user_id: int
    username: str
    groups: Tuple[str, ...]
    app_password_id: int
    scope: str


@dataclass(frozen=True)
class AppPasswordRevocation:
    """App passwords that stopped working, as revocation listeners receive it.

    ``reason`` is ``"revoked"`` (the user or an admin revoked these) or
    ``"account_disabled"`` (the account was disabled, so all of its passwords
    stop working; they are not marked revoked and work again if it is
    re-enabled).
    """

    user_id: int
    username: str
    app_password_ids: Tuple[int, ...]
    scopes: Tuple[str, ...]
    reason: str


RevocationListener = Callable[[AppPasswordRevocation], Union[None, Awaitable[None]]]

_listeners: List[RevocationListener] = []
_default_engine: Optional[AsyncEngine] = None
_decoy_hash: Optional[str] = None


def bind_engine(engine: Optional[AsyncEngine]) -> None:
    """Make ``engine`` the one :func:`check_app_password` uses by default.

    ``txwtf.api.create_app`` binds its engine at startup, so a hub embedded in
    the same process calls ``check_app_password(username, password)`` without
    holding an engine of its own.
    """
    global _default_engine
    _default_engine = engine


def add_revocation_listener(listener: RevocationListener) -> Callable[[], None]:
    """Call ``listener`` whenever app passwords stop working; returns a remover.

    The listener may be a plain function or a coroutine function. It runs
    after the change is committed. An exception in it is logged and doesn't
    affect the revocation or the other listeners.
    """
    _listeners.append(listener)

    def remove() -> None:
        try:
            _listeners.remove(listener)
        except ValueError:
            pass

    return remove


async def _notify(revocation: AppPasswordRevocation) -> None:
    for listener in list(_listeners):
        try:
            result = listener(revocation)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception(
                "App password revocation listener %r failed (user %s)",
                listener,
                revocation.user_id,
            )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _random(length: int) -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(length))


def _decoy() -> str:
    """A real hash of a random secret, verified when there is no row to check.

    Built lazily and once: generating it costs as much as verifying it.
    """
    global _decoy_hash
    if _decoy_hash is None:
        _decoy_hash = generate_password_hash(_random(PASSWORD_LENGTH))
    return _decoy_hash


def _clean_name(name: Optional[str]) -> str:
    name = (name or "").strip()
    if not name:
        raise AppPasswordError("Give the app password a name")
    if len(name) > NAME_MAX_LENGTH:
        raise AppPasswordError(f"The name is longer than {NAME_MAX_LENGTH} characters")
    return name


def _check_scope(scope: Optional[str]) -> str:
    scope = (scope or "").strip()
    if scope not in SCOPES:
        raise AppPasswordError(
            f"Unknown scope {scope!r}; known scopes: {', '.join(sorted(SCOPES))}"
        )
    return scope


async def create_app_password(
    session: AsyncSession, user_id: int, name: str, scope: str = "nmdc"
) -> Tuple[AppPassword, str]:
    """Make an app password for ``user_id``; returns the row and the secret.

    The secret is not stored and can't be retrieved later: the caller shows
    it to the user once.
    """
    name = _clean_name(name)
    scope = _check_scope(scope)
    live = await list_app_passwords(session, user_id)
    if len(live) >= MAX_PER_USER:
        raise AppPasswordError(
            f"An account can hold at most {MAX_PER_USER} app passwords; "
            "revoke one first"
        )

    # A collision on a 10-character public id is vanishingly rare, but it is
    # cheap to be sure: the unique index would otherwise turn it into a 500.
    for _ in range(5):
        public_id = _random(PUBLIC_ID_LENGTH)
        taken = (
            await session.exec(
                select(AppPassword.id).where(AppPassword.public_id == public_id)
            )
        ).first()
        if taken is None:
            break
    else:  # pragma: no cover - would need five collisions in a row
        raise AppPasswordError("Could not allocate an app password id", 500)

    secret = public_id + _random(SECRET_LENGTH)
    secret_hash = await anyio.to_thread.run_sync(generate_password_hash, secret)
    row = AppPassword(
        user_id=user_id,
        public_id=public_id,
        name=name,
        scope=scope,
        secret_hash=secret_hash,
        created_time=_now(),
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row, secret


async def list_app_passwords(
    session: AsyncSession, user_id: int, include_revoked: bool = False
) -> List[AppPassword]:
    """The account's app passwords, newest first; live ones only by default."""
    statement = select(AppPassword).where(AppPassword.user_id == user_id)
    if not include_revoked:
        statement = statement.where(AppPassword.revoked_time.is_(None))
    statement = statement.order_by(AppPassword.id.desc())
    return list((await session.exec(statement)).all())


async def _own_live_password(
    session: AsyncSession, user_id: int, app_password_id: int
) -> AppPassword:
    row = await session.get(AppPassword, app_password_id)
    # Someone else's password reads as missing, not forbidden, so ids can't be
    # probed for existence.
    if row is None or row.user_id != user_id or row.revoked_time is not None:
        raise AppPasswordError("No such app password", 404)
    return row


async def rename_app_password(
    session: AsyncSession, user_id: int, app_password_id: int, name: str
) -> AppPassword:
    """Rename one of the account's live app passwords."""
    name = _clean_name(name)
    row = await _own_live_password(session, user_id, app_password_id)
    row.name = name
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def revoke_app_password(
    session: AsyncSession, user_id: int, app_password_id: int
) -> AppPassword:
    """Revoke one of the account's app passwords and tell the listeners."""
    row = await _own_live_password(session, user_id, app_password_id)
    row.revoked_time = _now()
    session.add(row)
    await session.commit()
    await session.refresh(row)

    user = await session.get(User, user_id)
    await _notify(
        AppPasswordRevocation(
            user_id=user_id,
            username=user.username if user is not None else "",
            app_password_ids=(row.id,),
            scopes=(row.scope,),
            reason="revoked",
        )
    )
    return row


async def notify_account_disabled(session: AsyncSession, user: User) -> None:
    """Tell the listeners that a disabled account's app passwords stopped working.

    Called after the account is disabled and committed. The passwords are left
    as they are: :func:`check_app_password` refuses a disabled account, and they
    work again if the account is re-enabled.
    """
    live = await list_app_passwords(session, user.id)
    if not live:
        return
    await _notify(
        AppPasswordRevocation(
            user_id=user.id,
            username=user.username,
            app_password_ids=tuple(r.id for r in live),
            scopes=tuple(sorted({r.scope for r in live})),
            reason="account_disabled",
        )
    )


async def _groups_of(session: AsyncSession, user_id: int) -> Tuple[str, ...]:
    rows = await session.exec(
        select(Group.name)
        .join(GroupAssociation, GroupAssociation.group_id == Group.id)
        .where(GroupAssociation.user_id == user_id)
    )
    return tuple(sorted(rows.all()))


async def check_app_password_in_session(
    session: AsyncSession, username: str, password: str, scope: str = "nmdc"
) -> Optional[AppPasswordAccount]:
    """:func:`check_app_password` on a session the caller holds."""
    username = username or ""
    password = password or ""
    if scope not in SCOPES:
        # A caller's mistake, not a guess: no need to spend a hash on it.
        return None

    row: Optional[AppPassword] = None
    user: Optional[User] = None
    if len(password) == PASSWORD_LENGTH:
        row = (
            await session.exec(
                select(AppPassword).where(
                    AppPassword.public_id == password[:PUBLIC_ID_LENGTH]
                )
            )
        ).first()
    if row is not None:
        user = await session.get(User, row.user_id)

    usable = (
        row is not None
        and user is not None
        and user.username == username
        and row.scope == scope
        and row.revoked_time is None
        and bool(user.enabled)
        and not user.home_domain  # shadow accounts log in at their home only
    )
    # Exactly one hash on every path: against the row's hash when it could
    # log in, against the decoy otherwise. werkzeug's check compares in
    # constant time, and it runs off the event loop (~100ms of CPU).
    stored = row.secret_hash if usable else _decoy()
    ok = await anyio.to_thread.run_sync(check_password_hash, stored, password)
    if not (usable and ok):
        return None

    row.last_used_time = _now()
    session.add(row)
    await session.commit()
    return AppPasswordAccount(
        user_id=user.id,
        username=user.username,
        groups=await _groups_of(session, user.id),
        app_password_id=row.id,
        scope=row.scope,
    )


async def check_app_password(
    username: str,
    password: str,
    scope: str = "nmdc",
    *,
    engine: Optional[AsyncEngine] = None,
) -> Optional[AppPasswordAccount]:
    """The account ``username`` + ``password`` logs in to for ``scope``, or None.

    None for every failure alike: an unknown user, a wrong or revoked
    password, another scope, a disabled or shadow account. Each failure costs
    the same single hash. On success it records ``last_used_time``.

    ``engine`` defaults to the one ``txwtf.api.create_app`` bound
    (:func:`bind_engine`).
    """
    engine = engine or _default_engine
    if engine is None:
        raise RuntimeError(
            "check_app_password needs an engine: pass engine= or call bind_engine()"
        )
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        return await check_app_password_in_session(session, username, password, scope)
