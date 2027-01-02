"""
FreeIPA JSON-RPC client.

txwtf pushes the people and the machine policy it owns into a FreeIPA domain
(docs/roadmap/FREEIPA_INTEGRATION.md). This module is the transport: an async
client for FreeIPA's JSON-RPC API over ``httpx``, with typed operations for the
commands the sync uses and a raw :meth:`FreeIPAClient.call` for the rest.

Configuration is read from settings under the ``freeipa`` parent:

    freeipa.enabled          - the switch; off by default
    freeipa.server           - the FreeIPA server's FQDN, e.g. "ipa1.ipa.tx.wtf"
    freeipa.address          - optional host[:port] to dial instead of server
                               (TLS still checks the certificate against server)
    freeipa.username         - the service account, default "txwtf-sync"
    freeipa.password         - its password (a secret: never shown or logged)
    freeipa.ca_file          - path to the IPA CA certificate (PEM); the system
                               trust store when unset
    freeipa.timeout_seconds  - per-request timeout (default 30)
    freeipa.max_concurrency  - requests in flight at once (default 4)
    freeipa.max_retries      - retries of a transient failure (default 3)

FreeIPA's API (https://freeipa.readthedocs.io/en/latest/api/jsonrpc_usage.html):

    POST /ipa/session/login_password  (form: user, password; Referer required)
    POST /ipa/session/json            {"method", "params": [args, options], "id"}

A session is the ``ipa_session`` cookie the login sets. A call that answers 401
has outlived it; the client logs in again once and repeats the call. Errors come
back as ``{"error": {"code", "name", "message", ...}}`` and map to the
:class:`FreeIPAError` subclasses below.

Nothing here logs a password, a one-time password, a cookie or a request body.
"""

from __future__ import annotations

import asyncio
import logging
import random
import ssl
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

import httpx

logger = logging.getLogger(__name__)

SETTINGS_GROUP = "freeipa"

DEFAULT_ENABLED = False
DEFAULT_USERNAME = "txwtf-sync"
DEFAULT_TIMEOUT_SECONDS = 30
DEFAULT_MAX_CONCURRENCY = 4
DEFAULT_MAX_RETRIES = 3

#: The API version every call sends. FreeIPA accepts any version up to its own,
#: so this is the oldest one the client relies on (FreeIPA 4.9, RHEL 8.6+), not
#: the newest: a call sent without one draws a ``VersionMissing`` warning.
API_VERSION = "2.245"

_SESSION_COOKIE = "ipa_session"
_LOGIN_PATH = "/ipa/session/login_password"
_JSON_PATH = "/ipa/session/json"

#: Statuses worth another try: the request may not have been served.
_RETRY_STATUSES = frozenset({429, 502, 503, 504})
_BACKOFF_BASE = 0.5
_BACKOFF_CAP = 8.0

#: Member-command failures that mean the membership is already as asked.
_MEMBER_NOOPS = (
    "this entry is already a member",
    "this entry is not a member",
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class FreeIPAError(Exception):
    """FreeIPA refused a call, or could not be reached.

    ``code`` and ``name`` are FreeIPA's (``4001``, ``"NotFound"``); a transport
    failure has code 0. ``message`` is FreeIPA's own text, which names the
    entry but never carries the request's options.
    """

    def __init__(
        self,
        message: str,
        *,
        code: int = 0,
        name: str = "",
        data: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.name = name
        self.data = data or {}

    def __str__(self) -> str:
        if self.name:
            return f"{self.name} ({self.code}): {self.message}"
        return self.message


class FreeIPAUnavailable(FreeIPAError):
    """The server did not answer usefully: a transport error, a timeout, or a
    5xx/429 that outlasted the retries."""


class FreeIPAAuthError(FreeIPAError):
    """The service account could not sign in (or its session was refused).

    ``reason`` is FreeIPA's ``X-IPA-Rejection-Reason`` when it sent one:
    ``invalid-password``, ``password-expired``, ``krbprincipal-expired``,
    ``denied``.
    """

    def __init__(self, message: str, *, reason: str = "", **kw):
        super().__init__(message, **kw)
        self.reason = reason


class FreeIPANotFound(FreeIPAError):
    """NotFound (4001)."""


class FreeIPADuplicate(FreeIPAError):
    """DuplicateEntry (4002), or ManagedGroupExistsError (4024): a user whose
    uid an existing group already holds (FreeIPA makes a private group of the
    same name for every user)."""


class FreeIPANoChange(FreeIPAError):
    """EmptyModlist (4202): the entry already holds what was asked."""


class FreeIPAAccessDenied(FreeIPAError):
    """ACIError (2100): the service account lacks a privilege."""


class FreeIPAValidationError(FreeIPAError):
    """FreeIPA rejected a value or a missing option (3005-3009)."""


class FreeIPAAlreadyInState(FreeIPAError):
    """AlreadyActive (4009) / AlreadyInactive (4010)."""


class FreeIPAMemberError(FreeIPAError):
    """A member command reported failures other than "already a member" /
    "not a member". ``failures`` lists ``(attribute, kind, name, reason)``."""

    def __init__(self, message: str, failures: List[Tuple[str, str, str, str]]):
        super().__init__(message, name="MemberFailed")
        self.failures = failures


_ERROR_CLASSES: Dict[int, type] = {
    2100: FreeIPAAccessDenied,
    3005: FreeIPAValidationError,
    3007: FreeIPAValidationError,
    3008: FreeIPAValidationError,
    3009: FreeIPAValidationError,
    4001: FreeIPANotFound,
    4002: FreeIPADuplicate,
    4024: FreeIPADuplicate,
    4009: FreeIPAAlreadyInState,
    4010: FreeIPAAlreadyInState,
    4202: FreeIPANoChange,
}


def error_from_response(error: Dict[str, Any]) -> FreeIPAError:
    """Build the right :class:`FreeIPAError` from a response's ``error``."""
    try:
        code = int(error.get("code") or 0)
    except (TypeError, ValueError):
        code = 0
    name = str(error.get("name") or "")
    message = str(error.get("message") or name or "FreeIPA error")
    data = error.get("data") if isinstance(error.get("data"), dict) else None
    if 1000 <= code < 1300:
        cls: type = FreeIPAAuthError
    else:
        cls = _ERROR_CLASSES.get(code, FreeIPAError)
    return cls(message, code=code, name=name, data=data)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class FreeIPAConfig:
    """How to reach a FreeIPA server and sign in to it."""

    enabled: bool = DEFAULT_ENABLED
    server: str = ""
    address: str = ""
    username: str = DEFAULT_USERNAME
    password: str = field(default="", repr=False)
    ca_file: str = ""
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    max_retries: int = DEFAULT_MAX_RETRIES

    @property
    def configured(self) -> bool:
        """True when the server, the account and its password are all set."""
        return bool(self.server and self.username and self.password)

    @property
    def base_url(self) -> str:
        return f"https://{self.address or self.server}"

    @property
    def referer(self) -> str:
        return f"https://{self.server}/ipa"

    def public(self) -> Dict[str, Any]:
        """The settings an admin may see: everything but the password."""
        return {
            "enabled": self.enabled,
            "server": self.server,
            "address": self.address,
            "username": self.username,
            "password_configured": bool(self.password),
            "ca_file": self.ca_file,
            "timeout_seconds": self.timeout_seconds,
            "max_concurrency": self.max_concurrency,
            "max_retries": self.max_retries,
        }


async def _setting(session, key: str) -> Optional[str]:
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


async def get_freeipa_config(session) -> FreeIPAConfig:
    """The ``freeipa.*`` settings in force.

    These are server-level settings, read past the ownership check like
    ``miab.*``: the routes that reach this already checked their own
    permission.
    """
    return FreeIPAConfig(
        enabled=_bool(await _setting(session, "enabled"), DEFAULT_ENABLED),
        server=(await _setting(session, "server") or "").strip().lower(),
        address=(await _setting(session, "address") or "").strip(),
        username=(await _setting(session, "username") or "").strip()
        or DEFAULT_USERNAME,
        password=await _setting(session, "password") or "",
        ca_file=(await _setting(session, "ca_file") or "").strip(),
        timeout_seconds=_int(
            await _setting(session, "timeout_seconds"),
            DEFAULT_TIMEOUT_SECONDS,
            1,
            600,
        ),
        max_concurrency=_int(
            await _setting(session, "max_concurrency"), DEFAULT_MAX_CONCURRENCY, 1, 32
        ),
        max_retries=_int(
            await _setting(session, "max_retries"), DEFAULT_MAX_RETRIES, 0, 10
        ),
    )


# name: (key, kind, low, high)
_ADMIN_FIELDS = {
    "enabled": ("enabled", bool, None, None),
    "server": ("server", "host", None, None),
    "address": ("address", "address", None, None),
    "username": ("username", str, None, None),
    "password": ("password", "secret", None, None),
    "ca_file": ("ca_file", str, None, None),
    "timeout_seconds": ("timeout_seconds", int, 1, 600),
    "max_concurrency": ("max_concurrency", int, 1, 32),
    "max_retries": ("max_retries", int, 0, 10),
}


def _valid_hostname(value: str) -> bool:
    if not value or len(value) > 253 or value.endswith("."):
        return False
    labels = value.split(".")
    if len(labels) < 2:
        return False
    for label in labels:
        if not 1 <= len(label) <= 63 or label.startswith("-") or label.endswith("-"):
            return False
        if not all(c.isalnum() or c == "-" for c in label) or not label.isascii():
            return False
    return True


def _valid_address(value: str) -> bool:
    """``host``, ``host:port``, ``1.2.3.4[:port]``, ``[v6]`` or ``[v6]:port``."""
    import ipaddress

    if value.startswith("["):
        inside, _, rest = value[1:].partition("]")
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return False
        if rest and not 0 < int(rest[1:]) < 65536:
            return False
        try:
            return ipaddress.ip_address(inside).version == 6
        except ValueError:
            return False
    host, sep, port = value.rpartition(":")
    if not sep:
        host, port = value, ""
    elif not (port.isdigit() and 0 < int(port) < 65536):
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return _valid_hostname(host.lower()) or host == "localhost"


async def set_freeipa_settings(session, changes: Dict[str, Any]) -> FreeIPAConfig:
    """Store the given ``freeipa.*`` settings (any subset).

    ``ValueError`` for an unknown name or a bad value, and nothing is stored
    then. An empty ``password`` leaves the stored one alone, so an admin form
    that never shows the password can be saved without clearing it.
    """
    from txwtf.core import set_setting
    from txwtf.core.content_retention import _as_root

    staged = []
    for name, value in changes.items():
        if name not in _ADMIN_FIELDS:
            raise ValueError("unknown setting: {}".format(name))
        key, kind, low, high = _ADMIN_FIELDS[name]
        if kind is bool:
            if not isinstance(value, bool):
                raise ValueError("{} must be true or false".format(name))
            stored = "1" if value else "0"
        elif kind is int:
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError("{} must be a whole number".format(name))
            if not low <= value <= high:
                raise ValueError("{} must be {} to {}".format(name, low, high))
            stored = str(value)
        else:
            if value is not None and not isinstance(value, str):
                raise ValueError("{} must be a string".format(name))
            stored = (value or "").strip()
            if kind == "secret":
                if not stored:
                    continue
                stored = value
            elif kind == "host" and stored:
                stored = stored.lower()
                if not _valid_hostname(stored):
                    raise ValueError("server must be a fully qualified host name")
            elif kind == "address" and stored and not _valid_address(stored):
                raise ValueError("address must be a host or IP, with an optional :port")
        staged.append((key, stored))
    with _as_root(session):
        for key, stored in staged:
            await set_setting(session, SETTINGS_GROUP, key, stored)
    return await get_freeipa_config(session)


def ssl_context(config: FreeIPAConfig) -> ssl.SSLContext:
    """A verifying TLS context: the IPA CA when one is configured, else the
    system's trust store. There is deliberately no way to turn checking off."""
    if config.ca_file:
        return ssl.create_default_context(cafile=config.ca_file)
    return ssl.create_default_context()


# ---------------------------------------------------------------------------
# Typed results
# ---------------------------------------------------------------------------


def _one(entry: Dict[str, Any], key: str, default: Any = None) -> Any:
    """FreeIPA returns most attributes as one-element lists."""
    value = entry.get(key)
    if isinstance(value, (list, tuple)):
        return value[0] if value else default
    return default if value is None else value


def _many(entry: Dict[str, Any], key: str) -> List[Any]:
    value = entry.get(key)
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _flag(entry: Dict[str, Any], key: str, default: bool = False) -> bool:
    value = _one(entry, key, default)
    if isinstance(value, str):
        return value.strip().upper() == "TRUE"
    return bool(value)


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass
class IPAUser:
    uid: str
    givenname: str = ""
    sn: str = ""
    cn: str = ""
    mail: List[str] = field(default_factory=list)
    ssh_public_keys: List[str] = field(default_factory=list)
    disabled: bool = False
    uidnumber: Optional[int] = None
    groups: List[str] = field(default_factory=list)
    auth_types: List[str] = field(default_factory=list)
    idp: Optional[str] = None
    idp_sub: Optional[str] = None
    preserved: bool = False
    #: Only returned with ``all=True``, like ``ipasshpubkey`` and ``cn``.
    userclass: List[str] = field(default_factory=list)

    @classmethod
    def from_entry(cls, entry: Dict[str, Any]) -> "IPAUser":
        return cls(
            uid=_one(entry, "uid", ""),
            givenname=_one(entry, "givenname", ""),
            sn=_one(entry, "sn", ""),
            cn=_one(entry, "cn", ""),
            mail=_many(entry, "mail"),
            ssh_public_keys=_many(entry, "ipasshpubkey"),
            disabled=_flag(entry, "nsaccountlock"),
            uidnumber=_int_or_none(_one(entry, "uidnumber")),
            groups=_many(entry, "memberof_group"),
            auth_types=_many(entry, "ipauserauthtype"),
            idp=_one(entry, "ipaidpconfiglink"),
            idp_sub=_one(entry, "ipaidpsub"),
            preserved=_flag(entry, "preserved"),
            userclass=_many(entry, "userclass"),
        )


@dataclass
class IPAGroup:
    cn: str
    description: str = ""
    gidnumber: Optional[int] = None
    users: List[str] = field(default_factory=list)
    groups: List[str] = field(default_factory=list)

    @classmethod
    def from_entry(cls, entry: Dict[str, Any]) -> "IPAGroup":
        return cls(
            cn=_one(entry, "cn", ""),
            description=_one(entry, "description", ""),
            gidnumber=_int_or_none(_one(entry, "gidnumber")),
            users=_many(entry, "member_user"),
            groups=_many(entry, "member_group"),
        )


@dataclass
class IPAHost:
    fqdn: str
    description: str = ""
    has_keytab: bool = False
    has_password: bool = False
    hostgroups: List[str] = field(default_factory=list)
    userclass: List[str] = field(default_factory=list)

    @classmethod
    def from_entry(cls, entry: Dict[str, Any]) -> "IPAHost":
        return cls(
            fqdn=_one(entry, "fqdn", ""),
            description=_one(entry, "description", ""),
            has_keytab=_flag(entry, "has_keytab"),
            has_password=_flag(entry, "has_password"),
            hostgroups=_many(entry, "memberof_hostgroup"),
            userclass=_many(entry, "userclass"),
        )


@dataclass
class IPAHostGroup:
    cn: str
    description: str = ""
    hosts: List[str] = field(default_factory=list)
    hostgroups: List[str] = field(default_factory=list)

    @classmethod
    def from_entry(cls, entry: Dict[str, Any]) -> "IPAHostGroup":
        return cls(
            cn=_one(entry, "cn", ""),
            description=_one(entry, "description", ""),
            hosts=_many(entry, "member_host"),
            hostgroups=_many(entry, "member_hostgroup"),
        )


@dataclass
class IPAHBACRule:
    cn: str
    description: str = ""
    enabled: bool = True
    usercategory: Optional[str] = None
    hostcategory: Optional[str] = None
    servicecategory: Optional[str] = None
    users: List[str] = field(default_factory=list)
    groups: List[str] = field(default_factory=list)
    hosts: List[str] = field(default_factory=list)
    hostgroups: List[str] = field(default_factory=list)
    services: List[str] = field(default_factory=list)
    servicegroups: List[str] = field(default_factory=list)

    @classmethod
    def from_entry(cls, entry: Dict[str, Any]) -> "IPAHBACRule":
        return cls(
            cn=_one(entry, "cn", ""),
            description=_one(entry, "description", ""),
            enabled=_flag(entry, "ipaenabledflag", True),
            usercategory=_one(entry, "usercategory"),
            hostcategory=_one(entry, "hostcategory"),
            servicecategory=_one(entry, "servicecategory"),
            users=_many(entry, "memberuser_user"),
            groups=_many(entry, "memberuser_group"),
            hosts=_many(entry, "memberhost_host"),
            hostgroups=_many(entry, "memberhost_hostgroup"),
            services=_many(entry, "memberservice_hbacsvc"),
            servicegroups=_many(entry, "memberservice_hbacsvcgroup"),
        )


@dataclass
class IPASudoRule:
    cn: str
    description: str = ""
    enabled: bool = True
    usercategory: Optional[str] = None
    hostcategory: Optional[str] = None
    cmdcategory: Optional[str] = None
    runasusercategory: Optional[str] = None
    runasgroupcategory: Optional[str] = None
    users: List[str] = field(default_factory=list)
    groups: List[str] = field(default_factory=list)
    hosts: List[str] = field(default_factory=list)
    hostgroups: List[str] = field(default_factory=list)
    options: List[str] = field(default_factory=list)

    @classmethod
    def from_entry(cls, entry: Dict[str, Any]) -> "IPASudoRule":
        return cls(
            cn=_one(entry, "cn", ""),
            description=_one(entry, "description", ""),
            enabled=_flag(entry, "ipaenabledflag", True),
            usercategory=_one(entry, "usercategory"),
            hostcategory=_one(entry, "hostcategory"),
            cmdcategory=_one(entry, "cmdcategory"),
            runasusercategory=_one(entry, "ipasudorunasusercategory"),
            runasgroupcategory=_one(entry, "ipasudorunasgroupcategory"),
            users=_many(entry, "memberuser_user"),
            groups=_many(entry, "memberuser_group"),
            hosts=_many(entry, "memberhost_host"),
            hostgroups=_many(entry, "memberhost_hostgroup"),
            options=_many(entry, "ipasudoopt"),
        )


@dataclass
class MemberResult:
    """What a member command did. ``failed`` lists ``(attribute, kind, name,
    reason)`` for every member FreeIPA did not add or remove, including the
    harmless "already a member" ones; :meth:`errors` leaves those out."""

    completed: int = 0
    failed: List[Tuple[str, str, str, str]] = field(default_factory=list)

    @classmethod
    def from_result(cls, result: Dict[str, Any]) -> "MemberResult":
        failed: List[Tuple[str, str, str, str]] = []
        for attr, kinds in (result.get("failed") or {}).items():
            if not isinstance(kinds, dict):
                continue
            for kind, entries in kinds.items():
                for item in entries or ():
                    if isinstance(item, (list, tuple)) and len(item) >= 2:
                        failed.append((attr, kind, str(item[0]), str(item[1])))
                    else:
                        failed.append((attr, kind, str(item), ""))
        return cls(completed=int(result.get("completed") or 0), failed=failed)

    def errors(self) -> List[Tuple[str, str, str, str]]:
        return [f for f in self.failed if f[3].strip().lower() not in _MEMBER_NOOPS]

    def merge(self, other: "MemberResult") -> "MemberResult":
        return MemberResult(
            completed=self.completed + other.completed,
            failed=self.failed + other.failed,
        )


# ---------------------------------------------------------------------------
# The client
# ---------------------------------------------------------------------------


def _backoff_delay(attempt: int) -> float:
    """Full-jitter exponential backoff (attempt 0 is the first retry)."""
    return random.uniform(0, min(_BACKOFF_CAP, _BACKOFF_BASE * (2**attempt)))


def _retry_after(resp: httpx.Response) -> Optional[float]:
    raw = resp.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(0.0, min(_BACKOFF_CAP * 4, float(raw)))
    except ValueError:
        return None


class FreeIPAClient:
    """Async client for one FreeIPA server.

    Use it as an async context manager so one connection pool and one session
    serve every call; :meth:`aclose` ends both. The first call signs in.

    ``transport`` replaces the network (tests pass ``httpx.MockTransport``);
    ``sleep`` replaces ``asyncio.sleep`` in the retry backoff.
    """

    def __init__(
        self,
        config: FreeIPAConfig,
        *,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        if not config.configured:
            raise ValueError("FreeIPAConfig requires server, username and password")
        self.config = config
        self._transport = transport
        self._sleep = sleep
        self._client: Optional[httpx.AsyncClient] = None
        self._cookie: Optional[str] = None
        self._generation = 0
        self._login_lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(max(1, int(config.max_concurrency)))
        self._ids = 0

    async def __aenter__(self) -> "FreeIPAClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        self._cookie = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            kwargs: Dict[str, Any] = {
                "base_url": self.config.base_url,
                "timeout": float(self.config.timeout_seconds),
                "follow_redirects": False,
            }
            if self._transport is not None:
                kwargs["transport"] = self._transport
            else:
                kwargs["verify"] = ssl_context(self.config)
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    def _headers(self, accept: str) -> Dict[str, str]:
        headers = {"Referer": self.config.referer, "Accept": accept}
        if self.config.address:
            # Dialled by address: name the server so its virtual host (which
            # redirects any other Host) answers.
            headers["Host"] = self.config.server
        return headers

    def _extensions(self) -> Dict[str, Any]:
        # The certificate is checked against the server's name, not the address.
        return {"sni_hostname": self.config.server} if self.config.address else {}

    async def _send(self, method: str, path: str, **kw) -> httpx.Response:
        """One request with the retry policy: transport errors and 429/5xx
        statuses are retried with backoff; everything else is returned."""
        attempts = max(0, int(self.config.max_retries)) + 1
        last: Optional[BaseException] = None
        for attempt in range(attempts):
            delay: Optional[float] = None
            try:
                async with self._slots:
                    resp = await self._http().request(
                        method, path, extensions=self._extensions(), **kw
                    )
            except httpx.TransportError as exc:
                last = exc
            else:
                if resp.status_code not in _RETRY_STATUSES:
                    return resp
                last = FreeIPAUnavailable(
                    f"FreeIPA answered HTTP {resp.status_code}",
                    code=0,
                    name=f"HTTP{resp.status_code}",
                )
                delay = _retry_after(resp)
            if attempt + 1 < attempts:
                await self._sleep(
                    delay if delay is not None else _backoff_delay(attempt)
                )
        if isinstance(last, FreeIPAUnavailable):
            raise last
        raise FreeIPAUnavailable(
            f"FreeIPA unreachable: {type(last).__name__}"
        ) from last

    async def login(self) -> None:
        """Sign in with the service account, replacing any session held."""
        resp = await self._send(
            "POST",
            _LOGIN_PATH,
            data={"user": self.config.username, "password": self.config.password},
            headers=self._headers("text/plain"),
        )
        if resp.status_code == 401:
            reason = resp.headers.get("X-IPA-Rejection-Reason", "")
            raise FreeIPAAuthError(
                "FreeIPA refused the service account's sign-in"
                + (f" ({reason})" if reason else ""),
                code=1000,
                name="AuthenticationError",
                reason=reason,
            )
        if resp.status_code != 200:
            raise FreeIPAUnavailable(
                f"FreeIPA sign-in answered HTTP {resp.status_code}",
                name=f"HTTP{resp.status_code}",
            )
        cookie = resp.cookies.get(_SESSION_COOKIE)
        if not cookie:
            raise FreeIPAAuthError(
                "FreeIPA sign-in set no session", code=1200, name="SessionError"
            )
        # Never let httpx's jar carry the session too: the header is the one copy.
        self._http().cookies.clear()
        self._cookie = cookie
        self._generation += 1

    async def change_password(self, user: str, old: str, new: str) -> None:
        """Change ``user``'s password as that user (FreeIPA's
        ``/ipa/session/change_password``), which needs no session.

        This is how an account replaces a password an admin set, which
        FreeIPA marks expired at first use. Raises :class:`FreeIPAAuthError`
        with FreeIPA's ``X-IPA-Pwchange-Result`` as ``reason``
        (``invalid-password``, ``policy-error``) when it is refused.
        """
        resp = await self._send(
            "POST",
            "/ipa/session/change_password",
            data={"user": user, "old_password": old, "new_password": new},
            headers=self._headers("text/plain"),
        )
        result = resp.headers.get("X-IPA-Pwchange-Result", "")
        if resp.status_code == 200 and result == "ok":
            return
        policy = resp.headers.get("X-IPA-Pwchange-Policy-Error", "")
        raise FreeIPAAuthError(
            f"FreeIPA refused the password change for {user}"
            + (f" ({result})" if result else f" (HTTP {resp.status_code})")
            + (f": {policy}" if policy else ""),
            code=1000,
            name="PasswordChangeError",
            reason=result or f"HTTP{resp.status_code}",
        )

    async def _ensure_session(self, seen_generation: Optional[int] = None) -> int:
        async with self._login_lock:
            # Another task may have signed in again while this one waited.
            if self._cookie is None or (
                seen_generation is not None and seen_generation == self._generation
            ):
                await self.login()
            return self._generation

    async def _post_json(self, payload: Dict[str, Any]) -> httpx.Response:
        headers = self._headers("application/json")
        headers["Cookie"] = f"{_SESSION_COOKIE}={self._cookie}"
        return await self._send("POST", _JSON_PATH, json=payload, headers=headers)

    async def call(self, method: str, *args: Any, **options: Any) -> Dict[str, Any]:
        """Run one FreeIPA command and return its ``result`` object.

        ``options`` are the command's options; ``version`` is added unless
        given. A ``None`` option is left out.
        """
        opts = {k: v for k, v in options.items() if v is not None}
        opts.setdefault("version", API_VERSION)
        self._ids += 1
        payload = {"method": method, "params": [list(args), opts], "id": self._ids}

        generation = await self._ensure_session()
        started = time.monotonic()
        try:
            resp = await self._post_json(payload)
        except FreeIPAUnavailable as exc:
            # A server that can't read a session cookie (its session key
            # changed, say) may close the connection rather than answer 401,
            # and would go on doing so for every call that carries it. If
            # that is what the retries met, sign in again once and repeat;
            # a server that is really down fails the sign-in too.
            if not isinstance(exc.__cause__, httpx.RemoteProtocolError):
                raise
            await self._ensure_session(seen_generation=generation)
            resp = await self._post_json(payload)
        if resp.status_code == 401:
            # The session expired: sign in once more and repeat the call.
            await self._ensure_session(seen_generation=generation)
            resp = await self._post_json(payload)
            if resp.status_code == 401:
                raise FreeIPAAuthError(
                    "FreeIPA refused the session", code=1200, name="SessionError"
                )
        if resp.status_code != 200:
            raise FreeIPAUnavailable(
                f"FreeIPA answered HTTP {resp.status_code} to {method}",
                name=f"HTTP{resp.status_code}",
            )
        try:
            body = resp.json()
        except ValueError as exc:
            raise FreeIPAUnavailable(
                f"FreeIPA sent a non-JSON reply to {method}"
            ) from exc
        error = body.get("error") if isinstance(body, dict) else None
        elapsed_ms = int((time.monotonic() - started) * 1000)
        # The primary key names the entry. Only a string is logged: a batch's
        # first argument is a command, options and all.
        key = args[0] if args and isinstance(args[0], str) else ""
        if error:
            err = error_from_response(error)
            logger.debug(
                "freeipa %s %s -> %s (%d ms)",
                method,
                key,
                err.name or err.code,
                elapsed_ms,
            )
            raise err
        logger.debug("freeipa %s %s -> ok (%d ms)", method, key, elapsed_ms)
        result = body.get("result") if isinstance(body, dict) else None
        return result if isinstance(result, dict) else {"result": result}

    async def batch(
        self, calls: Sequence[Tuple[str, Sequence[Any], Dict[str, Any]]]
    ) -> List[Any]:
        """Run several commands in one request (FreeIPA's ``batch``).

        Returns one entry per call, in order: its result object, or the
        :class:`FreeIPAError` it failed with (raised errors would lose the
        successes around them).
        """
        if not calls:
            return []
        methods = []
        for method, args, options in calls:
            opts = {k: v for k, v in (options or {}).items() if v is not None}
            opts.setdefault("version", API_VERSION)
            methods.append({"method": method, "params": [list(args), opts]})
        result = await self.call("batch", *methods)
        out: List[Any] = []
        for item in result.get("results") or []:
            if not isinstance(item, dict):
                out.append(FreeIPAError("FreeIPA sent an unreadable batch result"))
            elif item.get("error"):
                out.append(
                    error_from_response(
                        {
                            "code": item.get("error_code"),
                            "name": item.get("error_name"),
                            "message": item.get("error"),
                            "data": item.get("error_kw"),
                        }
                    )
                )
            else:
                out.append(item)
        return out

    # ---- server ---------------------------------------------------------

    async def ping(self) -> str:
        """FreeIPA's ping summary, e.g. "IPA server version 4.13.4. API
        version 2.257"."""
        return str((await self.call("ping")).get("summary") or "")

    async def whoami(self) -> Dict[str, Any]:
        return await self.call("whoami")

    async def server_api_version(self) -> Optional[str]:
        summary = await self.ping()
        marker = "API version "
        if marker in summary:
            return summary.split(marker, 1)[1].strip().rstrip(".")
        return None

    async def get_config(self) -> Dict[str, Any]:
        """The domain's ``config_show`` (``ipamaxusernamelength``, ...)."""
        return (await self.call("config_show")).get("result") or {}

    async def health_check(self) -> Dict[str, Any]:
        """Sign in and ping. Never raises; ``error`` says what went wrong."""
        try:
            summary = await self.ping()
            who = await self.whoami()
            return {
                "ok": True,
                "server": self.config.server,
                "summary": summary,
                "principal": (
                    who.get("arguments", [None])[0]
                    if isinstance(who.get("arguments"), list)
                    else None
                ),
                "error": None,
            }
        except FreeIPAError as exc:
            return {
                "ok": False,
                "server": self.config.server,
                "summary": None,
                "principal": None,
                "error": str(exc),
                "error_name": exc.name,
                "reason": getattr(exc, "reason", "") or None,
            }

    # ---- users ----------------------------------------------------------

    async def get_user(self, uid: str, *, all: bool = False) -> Optional[IPAUser]:
        """A user, or None. FreeIPA leaves ``cn``, ``userclass`` and the SSH
        keys themselves (``ipasshpubkey``) out unless ``all``."""
        try:
            result = await self.call("user_show", uid, all=all or None)
        except FreeIPANotFound:
            return None
        return IPAUser.from_entry(result.get("result") or {})

    async def find_users(
        self,
        criteria: str = "",
        *,
        in_group: Optional[str] = None,
        uid: Optional[str] = None,
        all: bool = False,
        sizelimit: int = 0,
    ) -> List[IPAUser]:
        result = await self.call(
            "user_find",
            criteria,
            in_group=in_group,
            uid=uid,
            all=all or None,
            sizelimit=sizelimit,
        )
        return [IPAUser.from_entry(e) for e in result.get("result") or []]

    async def add_user(
        self,
        uid: str,
        *,
        first: str,
        last: str,
        cn: Optional[str] = None,
        mail: Optional[Sequence[str]] = None,
        ssh_public_keys: Optional[Sequence[str]] = None,
        disabled: bool = False,
        **extra: Any,
    ) -> IPAUser:
        result = await self.call(
            "user_add",
            uid,
            givenname=first,
            sn=last,
            cn=cn,
            mail=list(mail) if mail else None,
            ipasshpubkey=list(ssh_public_keys) if ssh_public_keys else None,
            nsaccountlock=True if disabled else None,
            **extra,
        )
        return IPAUser.from_entry(result.get("result") or {})

    async def modify_user(self, uid: str, **attrs: Any) -> bool:
        """Set attributes on a user. False when nothing changed."""
        try:
            await self.call("user_mod", uid, **attrs)
        except FreeIPANoChange:
            return False
        return True

    async def set_user_ssh_keys(self, uid: str, keys: Sequence[str]) -> bool:
        """Replace a user's SSH public keys with ``keys`` (an empty list
        removes them all). False when they were already exactly these."""
        return await self.modify_user(uid, ipasshpubkey=list(keys))

    async def disable_user(self, uid: str) -> bool:
        """Lock a user. False when already locked."""
        try:
            await self.call("user_disable", uid)
        except FreeIPAAlreadyInState:
            return False
        return True

    async def enable_user(self, uid: str) -> bool:
        """Unlock a user. False when already unlocked."""
        try:
            await self.call("user_enable", uid)
        except FreeIPAAlreadyInState:
            return False
        return True

    async def delete_user(self, uid: str, *, preserve: bool = True) -> bool:
        """Delete (by default: preserve) a user. False when there was none."""
        try:
            await self.call("user_del", uid, preserve=preserve)
        except FreeIPANotFound:
            return False
        return True

    # ---- groups ---------------------------------------------------------

    async def get_group(self, name: str) -> Optional[IPAGroup]:
        try:
            result = await self.call("group_show", name)
        except FreeIPANotFound:
            return None
        return IPAGroup.from_entry(result.get("result") or {})

    async def add_group(
        self, name: str, *, description: Optional[str] = None, posix: bool = True
    ) -> IPAGroup:
        result = await self.call(
            "group_add",
            name,
            description=description,
            nonposix=None if posix else True,
        )
        return IPAGroup.from_entry(result.get("result") or {})

    async def ensure_group(
        self, name: str, *, description: Optional[str] = None, posix: bool = True
    ) -> Tuple[IPAGroup, bool]:
        """The group, created when missing. The flag is True when it was."""
        group = await self.get_group(name)
        if group is not None:
            return group, False
        try:
            return (
                await self.add_group(name, description=description, posix=posix),
                True,
            )
        except FreeIPADuplicate:
            group = await self.get_group(name)
            if group is None:
                raise
            return group, False

    async def delete_group(self, name: str) -> bool:
        try:
            await self.call("group_del", name)
        except FreeIPANotFound:
            return False
        return True

    async def _members(
        self, method: str, name: str, strict: bool, **members: Sequence[str]
    ) -> MemberResult:
        opts = {k: list(v) for k, v in members.items() if v}
        if not opts:
            return MemberResult()
        result = MemberResult.from_result(await self.call(method, name, **opts))
        errors = result.errors()
        if strict and errors:
            raise FreeIPAMemberError(
                f"{method} {name}: {len(errors)} member(s) failed", errors
            )
        return result

    async def add_group_members(
        self,
        name: str,
        *,
        users: Sequence[str] = (),
        groups: Sequence[str] = (),
        strict: bool = True,
    ) -> MemberResult:
        return await self._members(
            "group_add_member", name, strict, user=users, group=groups
        )

    async def remove_group_members(
        self,
        name: str,
        *,
        users: Sequence[str] = (),
        groups: Sequence[str] = (),
        strict: bool = True,
    ) -> MemberResult:
        return await self._members(
            "group_remove_member", name, strict, user=users, group=groups
        )

    # ---- hosts ----------------------------------------------------------

    async def get_host(self, fqdn: str) -> Optional[IPAHost]:
        try:
            result = await self.call("host_show", fqdn)
        except FreeIPANotFound:
            return None
        return IPAHost.from_entry(result.get("result") or {})

    async def add_host(
        self,
        fqdn: str,
        *,
        otp: Optional[str] = None,
        description: Optional[str] = None,
        userclass: Optional[Sequence[str]] = None,
        force: bool = True,
    ) -> Tuple[IPAHost, Optional[str]]:
        """Add a host with an enrollment (one-time) password.

        With ``otp`` the host takes that password; without one FreeIPA picks
        a random one. Returns the host and the password to hand to
        ``ipa-client-install --password``; FreeIPA keeps only its hash.
        ``force`` skips FreeIPA's DNS check, since machines register before
        they have records.
        """
        result = await self.call(
            "host_add",
            fqdn,
            description=description,
            userclass=list(userclass) if userclass else None,
            userpassword=otp,
            random=None if otp else True,
            force=force or None,
        )
        entry = result.get("result") or {}
        password = otp or _one(entry, "randompassword")
        return IPAHost.from_entry(entry), password

    async def reset_host_otp(self, fqdn: str, *, otp: Optional[str] = None) -> str:
        """Give a not-yet-enrolled host a new enrollment password."""
        result = await self.call(
            "host_mod",
            fqdn,
            userpassword=otp,
            random=None if otp else True,
        )
        password = otp or _one(result.get("result") or {}, "randompassword")
        if not password:
            raise FreeIPAError("FreeIPA returned no enrollment password")
        return password

    async def delete_host(self, fqdn: str) -> bool:
        try:
            await self.call("host_del", fqdn)
        except FreeIPANotFound:
            return False
        return True

    async def disable_host(self, fqdn: str) -> bool:
        """Remove a host's keytab and certificates (it must re-enroll).
        False when it was already disabled."""
        try:
            await self.call("host_disable", fqdn)
        except FreeIPAAlreadyInState:
            return False
        return True

    async def get_hostgroup(self, name: str) -> Optional[IPAHostGroup]:
        try:
            result = await self.call("hostgroup_show", name)
        except FreeIPANotFound:
            return None
        return IPAHostGroup.from_entry(result.get("result") or {})

    async def ensure_hostgroup(
        self, name: str, *, description: Optional[str] = None
    ) -> Tuple[IPAHostGroup, bool]:
        group = await self.get_hostgroup(name)
        if group is not None:
            return group, False
        try:
            result = await self.call("hostgroup_add", name, description=description)
        except FreeIPADuplicate:
            group = await self.get_hostgroup(name)
            if group is None:
                raise
            return group, False
        return IPAHostGroup.from_entry(result.get("result") or {}), True

    async def add_hostgroup_members(
        self,
        name: str,
        *,
        hosts: Sequence[str] = (),
        hostgroups: Sequence[str] = (),
        strict: bool = True,
    ) -> MemberResult:
        return await self._members(
            "hostgroup_add_member", name, strict, host=hosts, hostgroup=hostgroups
        )

    async def remove_hostgroup_members(
        self,
        name: str,
        *,
        hosts: Sequence[str] = (),
        hostgroups: Sequence[str] = (),
        strict: bool = True,
    ) -> MemberResult:
        return await self._members(
            "hostgroup_remove_member", name, strict, host=hosts, hostgroup=hostgroups
        )

    # ---- HBAC rules -----------------------------------------------------

    async def get_hbacrule(self, name: str) -> Optional[IPAHBACRule]:
        try:
            result = await self.call("hbacrule_show", name)
        except FreeIPANotFound:
            return None
        return IPAHBACRule.from_entry(result.get("result") or {})

    async def find_hbacrules(self, criteria: str = "") -> List[IPAHBACRule]:
        result = await self.call("hbacrule_find", criteria, sizelimit=0)
        return [IPAHBACRule.from_entry(e) for e in result.get("result") or []]

    async def add_hbacrule(
        self,
        name: str,
        *,
        description: Optional[str] = None,
        usercategory: Optional[str] = None,
        hostcategory: Optional[str] = None,
        servicecategory: Optional[str] = None,
    ) -> IPAHBACRule:
        result = await self.call(
            "hbacrule_add",
            name,
            description=description,
            accessruletype="allow",
            usercategory=usercategory,
            hostcategory=hostcategory,
            servicecategory=servicecategory,
        )
        return IPAHBACRule.from_entry(result.get("result") or {})

    async def delete_hbacrule(self, name: str) -> bool:
        try:
            await self.call("hbacrule_del", name)
        except FreeIPANotFound:
            return False
        return True

    async def enable_hbacrule(self, name: str) -> bool:
        """Enable a rule. FreeIPA answers success for one already enabled."""
        try:
            await self.call("hbacrule_enable", name)
        except (FreeIPAAlreadyInState, FreeIPANoChange):
            return False
        return True

    async def disable_hbacrule(self, name: str) -> bool:
        try:
            await self.call("hbacrule_disable", name)
        except (FreeIPAAlreadyInState, FreeIPANoChange):
            return False
        return True

    async def _rule_members(
        self,
        prefix: str,
        verb: str,
        name: str,
        strict: bool,
        parts: Sequence[Tuple[str, Dict[str, Sequence[str]]]],
    ) -> MemberResult:
        total = MemberResult()
        for suffix, members in parts:
            if any(members.values()):
                total = total.merge(
                    await self._members(
                        f"{prefix}_{verb}_{suffix}", name, False, **members
                    )
                )
        errors = total.errors()
        if strict and errors:
            raise FreeIPAMemberError(
                f"{prefix}_{verb} {name}: {len(errors)} member(s) failed", errors
            )
        return total

    async def add_hbacrule_members(
        self,
        name: str,
        *,
        users: Sequence[str] = (),
        groups: Sequence[str] = (),
        hosts: Sequence[str] = (),
        hostgroups: Sequence[str] = (),
        services: Sequence[str] = (),
        servicegroups: Sequence[str] = (),
        strict: bool = True,
    ) -> MemberResult:
        return await self._rule_members(
            "hbacrule",
            "add",
            name,
            strict,
            (
                ("user", {"user": users, "group": groups}),
                ("host", {"host": hosts, "hostgroup": hostgroups}),
                ("service", {"hbacsvc": services, "hbacsvcgroup": servicegroups}),
            ),
        )

    async def remove_hbacrule_members(
        self,
        name: str,
        *,
        users: Sequence[str] = (),
        groups: Sequence[str] = (),
        hosts: Sequence[str] = (),
        hostgroups: Sequence[str] = (),
        services: Sequence[str] = (),
        servicegroups: Sequence[str] = (),
        strict: bool = True,
    ) -> MemberResult:
        return await self._rule_members(
            "hbacrule",
            "remove",
            name,
            strict,
            (
                ("user", {"user": users, "group": groups}),
                ("host", {"host": hosts, "hostgroup": hostgroups}),
                ("service", {"hbacsvc": services, "hbacsvcgroup": servicegroups}),
            ),
        )

    # ---- sudo rules -----------------------------------------------------

    async def get_sudorule(self, name: str) -> Optional[IPASudoRule]:
        try:
            result = await self.call("sudorule_show", name)
        except FreeIPANotFound:
            return None
        return IPASudoRule.from_entry(result.get("result") or {})

    async def find_sudorules(self, criteria: str = "") -> List[IPASudoRule]:
        result = await self.call("sudorule_find", criteria, sizelimit=0)
        return [IPASudoRule.from_entry(e) for e in result.get("result") or []]

    async def add_sudorule(
        self,
        name: str,
        *,
        description: Optional[str] = None,
        usercategory: Optional[str] = None,
        hostcategory: Optional[str] = None,
        cmdcategory: Optional[str] = None,
        runasusercategory: Optional[str] = None,
        runasgroupcategory: Optional[str] = None,
    ) -> IPASudoRule:
        result = await self.call(
            "sudorule_add",
            name,
            description=description,
            usercategory=usercategory,
            hostcategory=hostcategory,
            cmdcategory=cmdcategory,
            ipasudorunasusercategory=runasusercategory,
            ipasudorunasgroupcategory=runasgroupcategory,
        )
        return IPASudoRule.from_entry(result.get("result") or {})

    async def delete_sudorule(self, name: str) -> bool:
        try:
            await self.call("sudorule_del", name)
        except FreeIPANotFound:
            return False
        return True

    async def add_sudorule_members(
        self,
        name: str,
        *,
        users: Sequence[str] = (),
        groups: Sequence[str] = (),
        hosts: Sequence[str] = (),
        hostgroups: Sequence[str] = (),
        strict: bool = True,
    ) -> MemberResult:
        return await self._rule_members(
            "sudorule",
            "add",
            name,
            strict,
            (
                ("user", {"user": users, "group": groups}),
                ("host", {"host": hosts, "hostgroup": hostgroups}),
            ),
        )

    async def remove_sudorule_members(
        self,
        name: str,
        *,
        users: Sequence[str] = (),
        groups: Sequence[str] = (),
        hosts: Sequence[str] = (),
        hostgroups: Sequence[str] = (),
        strict: bool = True,
    ) -> MemberResult:
        return await self._rule_members(
            "sudorule",
            "remove",
            name,
            strict,
            (
                ("user", {"user": users, "group": groups}),
                ("host", {"host": hosts, "hostgroup": hostgroups}),
            ),
        )

    async def add_sudorule_option(self, name: str, option: str) -> bool:
        """Add a sudoers option (``!authenticate``). False when present
        (FreeIPA answers DuplicateEntry)."""
        try:
            await self.call("sudorule_add_option", name, ipasudoopt=option)
        except (FreeIPADuplicate, FreeIPANoChange):
            return False
        return True

    async def remove_sudorule_option(self, name: str, option: str) -> bool:
        try:
            await self.call("sudorule_remove_option", name, ipasudoopt=option)
        except (FreeIPANotFound, FreeIPANoChange):
            return False
        except FreeIPAError as exc:
            if exc.code == 4026:  # AttrValueNotFound
                return False
            raise
        return True
