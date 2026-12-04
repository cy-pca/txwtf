"""Country deny/allow policy (TA6 of docs/roadmap/TRAFFIC_ANALYTICS.md).

The policy is one setting, ``traffic.country_policy``, a JSON object:

- ``mode``: ``off`` (the default), ``deny`` (refuse the listed countries) or
  ``allow`` (refuse every country not listed).
- ``countries``: ISO 3166-1 alpha-2 codes.
- ``admit_unknown``: whether addresses GeoLite2 cannot place (private ranges,
  unknown, or no database installed) are admitted. True by default.
- ``exempt_federation``: the federation protocol paths (signed server-to-server
  calls, governed by federation trust instead) are not checked. True by
  default.
- ``exempt_backchannel``: back-channel endpoints other servers call (the OIDC
  token, userinfo, JWKS, discovery, introspection and revocation endpoints,
  and webhooks) are not checked. True by default.
- ``exempt_user_ids``: accounts an admin lists as exempt.

Accounts holding ``TrafficCountryPolicyExempt`` are exempt too. The admin
group holds every permission code, so admins are.

Enforcement is in :class:`txwtf.api.country_policy.CountryPolicyMiddleware`,
and for logins here (:func:`check_login`): a login from a refused country has
its password checked as usual, but only an exempt account gets a session, and
every other attempt gets the country refusal, right password or not, so the
refusal says nothing about the account.

The policy is read through a short-lived per-process cache, so checking it
costs a dict lookup per request, and a change reaches every node within
:data:`POLICY_CACHE_SECONDS`.
"""

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core.errors import CountryRefusedError, SettingsError

logger = logging.getLogger(__name__)

MODE_OFF = "off"
MODE_DENY = "deny"
MODE_ALLOW = "allow"
MODES = (MODE_OFF, MODE_DENY, MODE_ALLOW)

#: The code recorded for an address GeoLite2 cannot place.
UNKNOWN_COUNTRY = "ZZ"

SETTING_GROUP = "traffic"
SETTING_KEY = "country_policy"

#: How long a node keeps the policy before reading it again.
POLICY_CACHE_SECONDS = 5.0
#: How long an account's exemption is remembered.
EXEMPT_CACHE_SECONDS = 30.0
_EXEMPT_CACHE_SIZE = 4096

#: An admin-listed exemption is for a few accounts, not a user directory.
MAX_EXEMPT_USERS = 1000

#: Where the middleware leaves a refusal for the login rule to apply. Only
#: the middleware writes it; nothing a client sends can set an ASGI scope key.
SCOPE_REFUSED = "txwtf.country_refused"
#: Set once an exempt account is known, so a WebSocket may be accepted.
SCOPE_EXEMPT = "txwtf.country_exempt"


@dataclass(frozen=True)
class CountryPolicy:
    mode: str = MODE_OFF
    countries: FrozenSet[str] = frozenset()
    admit_unknown: bool = True
    exempt_federation: bool = True
    exempt_backchannel: bool = True
    exempt_user_ids: FrozenSet[int] = field(default_factory=frozenset)

    @property
    def active(self) -> bool:
        return self.mode != MODE_OFF

    def refuses(self, country: Optional[str]) -> bool:
        """Whether a client from ``country`` (None: unplaced) is refused."""
        if self.mode == MODE_OFF:
            return False
        if not country or country == UNKNOWN_COUNTRY:
            return not self.admit_unknown
        if self.mode == MODE_DENY:
            return country in self.countries
        return country not in self.countries

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "countries": sorted(self.countries),
            "admit_unknown": self.admit_unknown,
            "exempt_federation": self.exempt_federation,
            "exempt_backchannel": self.exempt_backchannel,
            "exempt_user_ids": sorted(self.exempt_user_ids),
        }


def normalize_country(code: Any) -> str:
    """An ISO 3166-1 alpha-2 code, upper-cased; ValueError otherwise."""
    if not isinstance(code, str):
        raise ValueError("country codes must be strings")
    cleaned = code.strip().upper()
    if len(cleaned) != 2 or not cleaned.isascii() or not cleaned.isalpha():
        raise ValueError("not an ISO 3166-1 alpha-2 country code: {!r}".format(code))
    if cleaned == UNKNOWN_COUNTRY:
        raise ValueError(
            "ZZ is not a country; use admit_unknown for unplaced addresses"
        )
    return cleaned


def policy_from_dict(data: Dict[str, Any]) -> CountryPolicy:
    """Build a policy from stored or submitted fields; ValueError if invalid."""
    mode = data.get("mode", MODE_OFF)
    if mode not in MODES:
        raise ValueError("mode must be one of: {}".format(", ".join(MODES)))
    countries = frozenset(normalize_country(c) for c in data.get("countries") or ())
    if mode == MODE_ALLOW and not countries:
        # Every client refused but the exempt ones: almost certainly a mistake,
        # and one that takes the site down.
        raise ValueError("an allowlist needs at least one country")
    user_ids = frozenset(int(u) for u in data.get("exempt_user_ids") or ())
    if len(user_ids) > MAX_EXEMPT_USERS:
        raise ValueError("at most {} exempt accounts".format(MAX_EXEMPT_USERS))
    return CountryPolicy(
        mode=mode,
        countries=countries,
        admit_unknown=bool(data.get("admit_unknown", True)),
        exempt_federation=bool(data.get("exempt_federation", True)),
        exempt_backchannel=bool(data.get("exempt_backchannel", True)),
        exempt_user_ids=user_ids,
    )


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


async def read_policy(session: AsyncSession) -> CountryPolicy:
    """Read the stored policy; the default (off) when none is stored.

    A stored value that no longer parses is treated as off and logged, rather
    than refusing everyone.
    """
    from txwtf.core import get_setting

    try:
        raw = await get_setting(
            session, SETTING_GROUP, SETTING_KEY, check_ownership=False
        )
    except SettingsError:
        return CountryPolicy()
    if not raw:
        return CountryPolicy()
    try:
        return policy_from_dict(json.loads(raw))
    except (TypeError, ValueError) as e:
        logger.error("Ignoring an invalid country policy setting: %s", e)
        return CountryPolicy()


async def write_policy(session: AsyncSession, policy: CountryPolicy) -> CountryPolicy:
    """Store ``policy``. The caller authorizes; this writes as the system user."""
    from txwtf.core import set_setting
    from txwtf.core.content_retention import _as_root

    with _as_root(session):
        await set_setting(
            session,
            SETTING_GROUP,
            SETTING_KEY,
            json.dumps(policy.to_dict(), sort_keys=True),
        )
    invalidate_cache()
    _cache.store(policy)
    return policy


# ---------------------------------------------------------------------------
# Per-process cache
# ---------------------------------------------------------------------------


class _PolicyCache:
    def __init__(self):
        self.policy: Optional[CountryPolicy] = None
        self.loaded_at = 0.0

    def fresh(self) -> Optional[CountryPolicy]:
        if self.policy is not None and (
            time.monotonic() - self.loaded_at < POLICY_CACHE_SECONDS
        ):
            return self.policy
        return None

    def store(self, policy: CountryPolicy) -> None:
        self.policy = policy
        self.loaded_at = time.monotonic()


_cache = _PolicyCache()
# user id -> (exempt, when it was decided)
_exempt_cache: Dict[int, Tuple[bool, float]] = {}


def invalidate_cache() -> None:
    """Forget the cached policy and exemptions (tests, and after a change)."""
    _cache.policy = None
    _cache.loaded_at = 0.0
    _exempt_cache.clear()


async def current_policy(engine) -> CountryPolicy:
    """The policy in force, from the cache or the database.

    A read error keeps the last policy this process knew (off if none), so a
    database blip neither opens a closed site nor closes an open one.
    """
    policy = _cache.fresh()
    if policy is not None:
        return policy
    # No lock: when the cache expires, a few concurrent requests may each read
    # the setting once, which is cheaper than serializing every request.
    from txwtf.core.db import SYSTEM_USER_ID, get_session

    try:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            policy = await read_policy(session)
    except Exception as e:
        logger.warning("Could not read the country policy: %s", e)
        policy = _cache.policy or CountryPolicy()
    _cache.store(policy)
    return policy


async def is_exempt(
    session: AsyncSession, user_id: Optional[int], policy: CountryPolicy
) -> bool:
    """Whether an account is exempt: listed by an admin, or holding the
    exempt permission (admins hold every permission)."""
    if user_id is None:
        return False
    if user_id in policy.exempt_user_ids:
        return True
    cached = _exempt_cache.get(user_id)
    now = time.monotonic()
    if cached is not None and now - cached[1] < EXEMPT_CACHE_SECONDS:
        return cached[0]
    from txwtf.core import user_has_permission

    exempt = bool(
        await user_has_permission(
            session, user_id, PermissionCode.TrafficCountryPolicyExempt
        )
    )
    if len(_exempt_cache) >= _EXEMPT_CACHE_SIZE:
        _exempt_cache.clear()
    _exempt_cache[user_id] = (exempt, now)
    return exempt


# ---------------------------------------------------------------------------
# The login rule
# ---------------------------------------------------------------------------


def pending_refusal(request: Any) -> Optional[str]:
    """The country a login request was refused for, or None.

    The middleware lets a refused login through to the handler with this set,
    so that the password is checked as usual and an exempt account can still
    sign in. Anything without an ASGI scope (CLI, tests calling core
    directly) has no refusal.
    """
    scope = getattr(request, "scope", None)
    if not isinstance(scope, dict):
        return None
    return scope.get(SCOPE_REFUSED)


async def check_login(
    session: AsyncSession, request: Any, user_id: Optional[int]
) -> None:
    """Apply the login rule to a request the policy refused.

    No-op unless the middleware marked the request. ``user_id`` is the account
    the credentials named, or None when they named none; the caller decides
    whether the credentials were right and calls :func:`refuse` itself when
    they were not.
    """
    country = pending_refusal(request)
    if country is None:
        return
    policy = await read_policy_cached(session)
    if await is_exempt(session, user_id, policy):
        request.scope[SCOPE_EXEMPT] = True
        return
    raise CountryRefusedError(country)


def refuse(request: Any) -> None:
    """Raise the country refusal if the request carries one."""
    country = pending_refusal(request)
    if country is not None:
        raise CountryRefusedError(country)


async def read_policy_cached(session: AsyncSession) -> CountryPolicy:
    """The cached policy if fresh, else read through ``session``."""
    policy = _cache.fresh()
    if policy is not None:
        return policy
    policy = await read_policy(session)
    _cache.store(policy)
    return policy


# ---------------------------------------------------------------------------
# Admin API helpers
# ---------------------------------------------------------------------------


async def usernames_for(session: AsyncSession, user_ids: Iterable[int]) -> List[str]:
    from txwtf.core.model import User

    ids = sorted(set(user_ids))
    if not ids:
        return []
    rows = (
        await session.exec(select(User.id, User.username).where(User.id.in_(ids)))
    ).all()
    by_id = {row[0]: row[1] for row in rows}
    return [by_id[i] for i in ids if i in by_id]


async def user_ids_for(session: AsyncSession, usernames: Iterable[str]) -> List[int]:
    """Resolve usernames to ids; SettingsError naming any that don't exist."""
    from txwtf.core.model import User

    names = sorted({(n or "").strip() for n in usernames} - {""})
    if not names:
        return []
    if len(names) > MAX_EXEMPT_USERS:
        raise ValueError("at most {} exempt accounts".format(MAX_EXEMPT_USERS))
    rows = (
        await session.exec(
            select(User.id, User.username).where(User.username.in_(names))
        )
    ).all()
    found = {row[1]: row[0] for row in rows}
    missing = [n for n in names if n not in found]
    if missing:
        raise SettingsError(
            ErrorCode.InvalidInput, "Unknown account(s): {}".format(", ".join(missing))
        )
    return [found[n] for n in names]
