"""
Push txwtf's people and machine policy into FreeIPA.

F2 of docs/roadmap/FREEIPA_INTEGRATION.md. txwtf is the source of truth (D1):
this module computes what FreeIPA should hold from txwtf's tables and makes it
so, one way, with idempotent calls, so running it twice changes nothing.

- **Users** (D2-D4) are pushed when they are in a mapped group, own a machine
  or have been granted one; never guests, internal accounts or (unless
  ``freeipa.sync_federated``) shadow users. Each gets no password. One who is
  no longer eligible, or is disabled here, is disabled there, never deleted.
- **Groups** (D5) an admin maps, or that a machine grant names, become IPA
  groups named ``<prefix><name>`` whose membership is pushed in full.
- **Machines** (D7) are IPA hosts in the ``<prefix>machines`` host group, each
  with an HBAC rule and a sudo rule named ``<prefix>m<id>``.

Everything txwtf creates carries the prefix (``freeipa.name_prefix``, default
``txwtf-``) or, for users, the ``<prefix>managed`` user class, and txwtf
touches nothing else in the domain.

:func:`reconcile` does a run, for everything or for some users, groups and
machines. The periodic job (txwtf.core.jobs.FreeIPASyncJobManager) runs it in
full; :class:`ChangeQueue` runs it for what a commit just changed.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from sqlalchemy import event
from sqlmodel import select

from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.errors import TXWTFError
from txwtf.core.codes import ErrorCode
from txwtf.core.freeipa import (
    FreeIPAAuthError,
    FreeIPAClient,
    FreeIPAConfig,
    FreeIPADuplicate,
    FreeIPAError,
    FreeIPANotFound,
    FreeIPAUnavailable,
    IPAUser,
    _bool,
    _int,
    _setting,
    get_freeipa_config,
)
from txwtf.core.model import (
    FreeIPAAccount,
    FreeIPAAccountState,
    FreeIPAGroupMap,
    FederatedIdentity,
    Group,
    GroupAssociation,
    Machine,
    MachineGrant,
    MachineState,
    User,
    UserSSHKey,
)

logger = logging.getLogger(__name__)

DEFAULT_NAME_PREFIX = "txwtf-"
DEFAULT_SYNC_FEDERATED = False
DEFAULT_MAX_UID_LENGTH = 32

#: HBAC services a machine grant allows. sudo and sudo-i must be here: with
#: allow_all disabled, SSSD refuses sudo at the PAM account step without them;
#: a grant without sudo still matches no sudo rule.
MACHINE_HBAC_SERVICES = ("sshd", "login", "sudo", "sudo-i")
SUDO_OPTION_NO_PASSWORD = "!authenticate"
#: How txwtf's per-machine rules are described; the sweep deletes only these.
RULE_DESCRIPTION = "txwtf machine "

#: uids never pushed: system accounts every Linux machine has, and FreeIPA's
#: own. A txwtf user with one of these names is a conflict an admin resolves
#: with a uid override.
DENY_UIDS = frozenset(
    {
        "root",
        "bin",
        "daemon",
        "adm",
        "lp",
        "sync",
        "shutdown",
        "halt",
        "mail",
        "news",
        "uucp",
        "operator",
        "games",
        "gopher",
        "ftp",
        "nobody",
        "nfsnobody",
        "sshd",
        "dbus",
        "polkitd",
        "chrony",
        "tss",
        "rpc",
        "rpcuser",
        "postfix",
        "apache",
        "nginx",
        "dirsrv",
        "pkiuser",
        "ipaapi",
        "kdcproxy",
        "sssd",
        "unbound",
        "named",
        "ods",
        "admin",
        "admins",
        "editors",
        "ipausers",
        "host",
        "hosts",
        "users",
        "wheel",
        "sudo",
        "docker",
        "systemd",
    }
)
_DENY_PREFIXES = ("systemd-", "_")

#: FreeIPA's uid rule, lowercased (it lowercases uids itself).
_UID_RE = re.compile(r"^[a-z0-9_.][a-z0-9_.-]*[a-z0-9_.$-]?$")
_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_GROUP_NAME_RE = re.compile(r"^[a-z0-9_.][a-z0-9_.-]{0,252}$")


class FreeIPASyncError(TXWTFError):
    """A machine, grant or mapping that can't be made. ``code`` is an
    ErrorCode; ``status`` is the HTTP status the route answers with."""

    def __init__(self, code: ErrorCode, message: str, status: int = 400):
        super().__init__(code, message)
        self.message = message
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@dataclass
class SyncSettings:
    config: FreeIPAConfig
    host_domain: str = ""
    name_prefix: str = DEFAULT_NAME_PREFIX
    sync_federated: bool = DEFAULT_SYNC_FEDERATED
    max_uid_length: int = DEFAULT_MAX_UID_LENGTH

    @property
    def active(self) -> bool:
        return self.config.enabled and self.config.configured

    @property
    def user_group(self) -> str:
        """The marker group every pushed user is in."""
        return f"{self.name_prefix}users"

    @property
    def user_class(self) -> str:
        """The ``userclass`` value on every IPA user txwtf created."""
        return f"{self.name_prefix}managed"

    @property
    def hostgroup(self) -> str:
        return f"{self.name_prefix}machines"

    def rule_name(self, machine_id: int) -> str:
        return f"{self.name_prefix}m{machine_id}"

    def public(self) -> Dict[str, Any]:
        out = self.config.public()
        out.update(
            {
                "host_domain": self.host_domain,
                "name_prefix": self.name_prefix,
                "sync_federated": self.sync_federated,
                "max_uid_length": self.max_uid_length,
            }
        )
        return out


async def get_sync_settings(session) -> SyncSettings:
    prefix = (await _setting(session, "name_prefix") or "").strip().lower()
    if not prefix or not _GROUP_NAME_RE.match(prefix) or len(prefix) > 32:
        prefix = DEFAULT_NAME_PREFIX
    return SyncSettings(
        config=await get_freeipa_config(session),
        host_domain=(await _setting(session, "host_domain") or "").strip().lower(),
        name_prefix=prefix,
        sync_federated=_bool(
            await _setting(session, "sync_federated"), DEFAULT_SYNC_FEDERATED
        ),
        max_uid_length=_int(
            await _setting(session, "max_uid_length"), DEFAULT_MAX_UID_LENGTH, 8, 255
        ),
    )


_SYNC_FIELDS = {
    "host_domain": "host",
    "name_prefix": "prefix",
    "sync_federated": bool,
    "max_uid_length": int,
}


async def set_sync_settings(session, changes: Dict[str, Any]) -> SyncSettings:
    """Store ``freeipa.*`` settings: the connection ones (through
    txwtf.core.freeipa.set_freeipa_settings) and the sync ones. ValueError
    for a bad value, and nothing is stored then."""
    from txwtf.core import set_setting
    from txwtf.core.content_retention import _as_root
    from txwtf.core.freeipa import (
        _ADMIN_FIELDS,
        _valid_hostname,
        set_freeipa_settings,
    )

    connection = {}
    staged = []
    for name, value in changes.items():
        if name in _ADMIN_FIELDS:
            connection[name] = value
            continue
        kind = _SYNC_FIELDS.get(name)
        if kind is None:
            raise ValueError("unknown setting: {}".format(name))
        if kind is bool:
            if not isinstance(value, bool):
                raise ValueError("{} must be true or false".format(name))
            staged.append((name, "1" if value else "0"))
        elif kind is int:
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError("{} must be a whole number".format(name))
            if not 8 <= value <= 255:
                raise ValueError("{} must be 8 to 255".format(name))
            staged.append((name, str(value)))
        else:
            if not isinstance(value, str):
                raise ValueError("{} must be a string".format(name))
            stored = value.strip().lower()
            if kind == "host" and stored and not _valid_hostname(stored):
                raise ValueError("host_domain must be a DNS domain")
            if kind == "prefix" and (
                not stored or not _GROUP_NAME_RE.match(stored) or len(stored) > 32
            ):
                raise ValueError(
                    "name_prefix must be 1-32 characters of a-z, 0-9, '_', '.', '-'"
                )
            staged.append((name, stored))
    if connection:
        # Validates all of them before storing any.
        await set_freeipa_settings(session, connection)
    with _as_root(session):
        for key, stored in staged:
            await set_setting(session, "freeipa", key, stored)
    return await get_sync_settings(session)


# ---------------------------------------------------------------------------
# uids (D3, D4)
# ---------------------------------------------------------------------------


def uid_problem(uid: str, max_length: int) -> Optional[str]:
    """Why ``uid`` can't be pushed, or None."""
    if not uid or len(uid) > max_length:
        return f"uid {uid!r} is not 1-{max_length} characters"
    if not _UID_RE.match(uid):
        return f"uid {uid!r} is not a valid FreeIPA uid"
    if uid in DENY_UIDS or any(uid.startswith(p) for p in _DENY_PREFIXES):
        return f"uid {uid!r} is reserved"
    return None


def _sanitize_remote(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "", (name or "").lower())


def shadow_uid(
    remote_username: str,
    origin_domain: str,
    remote_subject: str,
    max_length: int = DEFAULT_MAX_UID_LENGTH,
) -> str:
    """A shadow user's uid, namespaced by home domain (D3).

    ``bob.peer.example`` when that is a valid uid within ``max_length``;
    otherwise the first 12 characters of the remote name and 8 hex digits of
    the identity's hash. Local uids have no dot, the full form at least two
    and the hashed form exactly one, so none can collide with another kind.
    """
    domain = (origin_domain or "").lower().rstrip(".")
    remote = (remote_username or "").lower()
    clean = _sanitize_remote(remote)
    full = f"{clean}.{domain}"
    if clean and clean == remote and len(full) <= max_length and _UID_RE.match(full):
        return full
    digest = hashlib.sha256(f"{domain}\0{remote_subject}".encode("utf-8")).hexdigest()[
        :8
    ]
    head = (clean or "user")[:12].strip(".-") or "user"
    return f"{head}.{digest}"


def name_parts(user: User) -> Tuple[str, str, str]:
    """``(givenname, sn, cn)`` for an IPA user from ``User.name`` (D4)."""
    name = " ".join((user.name or "").split())
    if not name:
        return user.username, user.username, user.username
    first, _, last = name.partition(" ")
    return first, (last or first), name


def ssh_keys_digest(lines: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted(lines)).encode()).hexdigest()


# ---------------------------------------------------------------------------
# The plan: what FreeIPA should hold, from txwtf's tables
# ---------------------------------------------------------------------------


@dataclass
class Plan:
    #: user id -> why eligible (for the admin view)
    eligible: Dict[int, str] = field(default_factory=dict)
    users: Dict[int, User] = field(default_factory=dict)
    identities: Dict[int, FederatedIdentity] = field(default_factory=dict)
    accounts: Dict[int, FreeIPAAccount] = field(default_factory=dict)
    keys: Dict[int, List[str]] = field(default_factory=dict)
    group_maps: Dict[int, FreeIPAGroupMap] = field(default_factory=dict)
    group_members: Dict[int, Set[int]] = field(default_factory=dict)
    machines: Dict[int, Machine] = field(default_factory=dict)
    grants: Dict[int, List[MachineGrant]] = field(default_factory=dict)


def _excluded(user: User, settings: SyncSettings) -> Optional[str]:
    from txwtf.core.mkt import ESCROW_SYSTEM_USERNAME

    if user.id == SYSTEM_USER_ID or user.username == ESCROW_SYSTEM_USERNAME:
        return "internal account"
    if user.is_guest:
        return "guest"
    if user.home_domain and not settings.sync_federated:
        return "federated account (freeipa.sync_federated is off)"
    return None


async def build_plan(session, settings: SyncSettings) -> Plan:
    plan = Plan()
    maps = (await session.exec(select(FreeIPAGroupMap))).all()
    plan.group_maps = {m.group_id: m for m in maps}
    machines = (await session.exec(select(Machine))).all()
    plan.machines = {m.id: m for m in machines}
    for grant in (await session.exec(select(MachineGrant))).all():
        plan.grants.setdefault(grant.machine_id, []).append(grant)

    group_ids = set(plan.group_maps)
    if group_ids:
        rows = (
            await session.exec(
                select(GroupAssociation).where(GroupAssociation.group_id.in_(group_ids))
            )
        ).all()
        for ga in rows:
            plan.group_members.setdefault(ga.group_id, set()).add(ga.user_id)

    reasons: Dict[int, str] = {}
    for gid, members in plan.group_members.items():
        for uid in members:
            reasons.setdefault(uid, f"member of a mapped group ({gid})")
    for machine in machines:
        reasons.setdefault(machine.owner_user_id, f"owns machine {machine.id}")
        for grant in plan.grants.get(machine.id, []):
            if grant.user_id is not None:
                reasons.setdefault(grant.user_id, f"granted machine {machine.id}")

    accounts = (await session.exec(select(FreeIPAAccount))).all()
    plan.accounts = {a.user_id: a for a in accounts}
    wanted = set(reasons) | set(plan.accounts)
    if wanted:
        users = (await session.exec(select(User).where(User.id.in_(wanted)))).all()
        plan.users = {u.id: u for u in users}
        idents = (
            await session.exec(
                select(FederatedIdentity).where(FederatedIdentity.user_id.in_(wanted))
            )
        ).all()
        plan.identities = {i.user_id: i for i in idents}
        for key in (
            await session.exec(select(UserSSHKey).where(UserSSHKey.user_id.in_(wanted)))
        ).all():
            line = f"{key.key_type} {key.key_data}"
            if key.comment:
                line = f"{line} {key.comment}"
            plan.keys.setdefault(key.user_id, []).append(line)
    for user_id, reason in reasons.items():
        user = plan.users.get(user_id)
        if user is not None and _excluded(user, settings) is None:
            plan.eligible[user_id] = reason
    return plan


def computed_uid(plan: Plan, user: User, settings: SyncSettings) -> str:
    if user.home_domain:
        ident = plan.identities.get(user.id)
        remote = ident.remote_username if ident else user.username.split("@", 1)[0]
        subject = ident.remote_subject if ident else user.username
        return shadow_uid(
            remote or "", user.home_domain, subject, settings.max_uid_length
        )
    return user.username.lower()


# ---------------------------------------------------------------------------
# Reconcile
# ---------------------------------------------------------------------------


@dataclass
class Report:
    ran: bool = True
    reason: Optional[str] = None
    users_created: int = 0
    users_updated: int = 0
    users_enabled: int = 0
    users_disabled: int = 0
    conflicts: int = 0
    errors: List[str] = field(default_factory=list)
    groups_changed: int = 0
    machines_changed: int = 0
    rules_removed: int = 0
    warnings: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__, errors=self.errors[:50])


_locks: Dict[int, asyncio.Lock] = {}


def _lock_for(engine) -> asyncio.Lock:
    lock = _locks.get(id(engine))
    if lock is None:
        lock = _locks[id(engine)] = asyncio.Lock()
    return lock


#: Tests set this to a ``FakeFreeIPA().transport()``; None means the network.
_transport = None


def set_transport(transport) -> None:
    global _transport
    _transport = transport


def make_client(config: FreeIPAConfig) -> FreeIPAClient:
    return FreeIPAClient(config, transport=_transport)


def _clip(text: str) -> str:
    return text if len(text) <= 500 else text[:497] + "..."


async def reconcile(
    engine,
    *,
    user_ids: Optional[Iterable[int]] = None,
    group_ids: Optional[Iterable[int]] = None,
    machine_ids: Optional[Iterable[int]] = None,
) -> Report:
    """Make FreeIPA match txwtf, for everything (no ids) or for the given
    users, groups and machines.

    A user's or machine's own failure is recorded on its row and the run goes
    on; FreeIPA being unreachable, or the service account refused, ends it.
    """
    full = user_ids is None and group_ids is None and machine_ids is None
    async with _lock_for(engine):
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            settings = await get_sync_settings(session)
            if not settings.config.enabled:
                return Report(ran=False, reason="freeipa_disabled")
            if not settings.config.configured:
                return Report(ran=False, reason="freeipa_not_configured")
            plan = await build_plan(session, settings)
            run = _Run(session, settings, plan, make_client(settings.config))
            try:
                async with run.client:
                    await run.execute(
                        full=full,
                        user_ids=set(user_ids or ()),
                        group_ids=set(group_ids or ()),
                        machine_ids=set(machine_ids or ()),
                    )
            except (FreeIPAUnavailable, FreeIPAAuthError) as exc:
                await session.commit()
                run.report.ran = False
                run.report.reason = _clip(str(exc))
                logger.warning("FreeIPA sync stopped: %s", exc)
                return run.report
            await session.commit()
            return run.report


class _Run:
    def __init__(self, session, settings: SyncSettings, plan: Plan, client):
        self.session = session
        self.settings = settings
        self.plan = plan
        self.client: FreeIPAClient = client
        self.report = Report()
        self.ipa_users: Dict[str, IPAUser] = {}

    # What txwtf manages, and so may remove from its own groups and rules.
    # Anything else there was put by someone else and stays (FreeIPA remains a
    # directory other applications read and administer).

    def _managed_uids(self) -> Set[str]:
        return {
            a.uid_override or a.uid
            for a in self.plan.accounts.values()
            if a.created_in_ipa or a.linked
        }

    def _managed_groups(self) -> Set[str]:
        return {m.ipa_name for m in self.plan.group_maps.values()}

    def _managed_hosts(self) -> Set[str]:
        return {m.fqdn for m in self.plan.machines.values()}

    # ---- users ----------------------------------------------------------

    async def execute(self, *, full, user_ids, group_ids, machine_ids) -> None:
        plan = self.plan
        if full:
            user_ids = set(plan.eligible) | set(plan.accounts)
            group_ids = set(plan.group_maps)
            machine_ids = set(plan.machines)
        else:
            # A group's or machine's change reaches the users it names.
            for gid in group_ids:
                user_ids |= plan.group_members.get(gid, set())
            for mid in machine_ids:
                machine = plan.machines.get(mid)
                if machine is not None:
                    user_ids.add(machine.owner_user_id)
                for grant in plan.grants.get(mid, []):
                    if grant.user_id is not None:
                        user_ids.add(grant.user_id)
                    if grant.group_id is not None:
                        group_ids.add(grant.group_id)
                        user_ids |= plan.group_members.get(grant.group_id, set())
            # ... and a user's change reaches the groups and machines naming them.
            for gid, members in plan.group_members.items():
                if members & user_ids:
                    group_ids.add(gid)
            for mid, machine in plan.machines.items():
                if machine.owner_user_id in user_ids or any(
                    g.user_id in user_ids or g.group_id in group_ids
                    for g in plan.grants.get(mid, [])
                ):
                    machine_ids.add(mid)
            # Only what FreeIPA holds or should: a commit that touched an
            # unmapped group or a user who was never eligible makes no call.
            user_ids &= set(plan.eligible) | set(plan.accounts)
            group_ids &= set(plan.group_maps)
            machine_ids &= set(plan.machines)
            if not (user_ids or group_ids or machine_ids):
                return

        await self.client.ensure_group(
            self.settings.user_group,
            description="Users txwtf manages (do not edit by hand)",
            posix=False,
        )
        if full:
            for user in await self.client.find_users(
                in_group=self.settings.user_group, all=True
            ):
                self.ipa_users[user.uid] = user
        marker = await self.client.get_group(self.settings.user_group)
        marker_members = set(marker.users if marker else [])

        for user_id in sorted(user_ids):
            await self._user(user_id, marker_members, full)
        for gid in sorted(group_ids):
            await self._group(gid)
        if machine_ids:
            await self.client.ensure_hostgroup(
                self.settings.hostgroup, description="Machines registered through txwtf"
            )
        for mid in sorted(machine_ids):
            await self._machine(mid)
        if full:
            await self._sweep_rules()
            allow_all = await self.client.get_hbacrule("allow_all")
            if allow_all is not None and allow_all.enabled:
                self.report.warnings.append(ALLOW_ALL_WARNING)

    async def _account_for(self, user: User) -> Optional[FreeIPAAccount]:
        """The user's account row, made (pending) on first eligibility. None,
        with a conflict recorded, when its uid is held by another row."""
        account = self.plan.accounts.get(user.id)
        if account is not None:
            return account
        uid = computed_uid(self.plan, user, self.settings)
        holder = (
            await self.session.exec(
                select(FreeIPAAccount).where(FreeIPAAccount.uid == uid)
            )
        ).first()
        account = FreeIPAAccount(user_id=user.id, uid=uid)
        if holder is not None:
            # Rows are unique by uid: park this one under a placeholder.
            account.uid = f"!conflict-{user.id}"
            account.state = FreeIPAAccountState.CONFLICT.value
            account.reason = _clip(
                f"uid {uid!r} already belongs to txwtf user {holder.user_id}"
            )
        self.session.add(account)
        await self.session.flush()
        self.plan.accounts[user.id] = account
        return account

    def _desired(self, user: User) -> Dict[str, Any]:
        first, last, cn = name_parts(user)
        mail = (
            [user.email]
            if user.email
            and user.email_verified
            and not user.email.endswith(".invalid")
            else []
        )
        return {
            "givenname": first,
            "sn": last,
            "cn": cn,
            "mail": mail,
            "ipasshpubkey": sorted(self.plan.keys.get(user.id, [])),
        }

    def _changes(self, desired: Dict[str, Any], current: IPAUser) -> Dict[str, Any]:
        have = {
            "givenname": current.givenname,
            "sn": current.sn,
            "cn": current.cn,
            "mail": sorted(current.mail),
            "ipasshpubkey": sorted(current.ssh_public_keys),
        }
        out = {}
        for key, value in desired.items():
            if key == "mail" and not value:
                # No verified address here: leave FreeIPA's (it fills in
                # uid@its default domain) rather than clear it every run.
                continue
            want = sorted(value) if isinstance(value, list) else value
            if have[key] != want:
                out[key] = value
        return out

    async def _user(self, user_id: int, marker_members: Set[str], full: bool) -> None:
        user = self.plan.users.get(user_id)
        if user is None:
            return
        eligible = user_id in self.plan.eligible and user.enabled
        account = self.plan.accounts.get(user_id)
        if not eligible:
            if account is not None and account.created_in_ipa:
                await self._disable(account)
            return
        account = await self._account_for(user)
        if account.state == FreeIPAAccountState.CONFLICT.value and not account.linked:
            # A conflict stays until an admin links or overrides it, unless the
            # computed uid has since come free (another user renamed away).
            if account.uid.startswith("!conflict-"):
                self.report.conflicts += 1
                return
        uid = account.uid_override or account.uid
        problem = uid_problem(uid, self.settings.max_uid_length)
        if problem and not account.linked:
            self._mark(account, FreeIPAAccountState.CONFLICT, problem)
            self.report.conflicts += 1
            return
        try:
            await self._push_user(user, account, uid, marker_members, full)
        except (FreeIPAUnavailable, FreeIPAAuthError):
            raise
        except FreeIPAError as exc:
            self._mark(account, FreeIPAAccountState.ERROR, str(exc))
            self.report.errors.append(f"user {user.id}: {exc}")

    async def _push_user(
        self,
        user: User,
        account: FreeIPAAccount,
        uid: str,
        marker_members: Set[str],
        full: bool,
    ) -> None:
        desired = self._desired(user)
        current = self.ipa_users.get(uid) if full else None
        if current is None:
            current = await self.client.get_user(uid, all=True)
        if current is None:
            if account.created_in_ipa and account.linked:
                self._mark(
                    account,
                    FreeIPAAccountState.ERROR,
                    f"the linked FreeIPA account {uid!r} no longer exists",
                )
                return
            try:
                current = await self.client.add_user(
                    uid,
                    first=desired["givenname"],
                    last=desired["sn"],
                    cn=desired["cn"],
                    mail=desired["mail"] or None,
                    ssh_public_keys=desired["ipasshpubkey"] or None,
                    userclass=[self.settings.user_class],
                )
            except FreeIPADuplicate as exc:
                # A user-private group or a preserved user holds the name.
                self._mark(account, FreeIPAAccountState.CONFLICT, str(exc))
                self.report.conflicts += 1
                return
            account.created_in_ipa = True
            self.report.users_created += 1
        else:
            ours = account.created_in_ipa or self.settings.user_class in (
                current.userclass
            )
            if not ours and not account.linked:
                self._mark(
                    account,
                    FreeIPAAccountState.CONFLICT,
                    f"uid {uid!r} is held by a FreeIPA account txwtf did not create",
                )
                self.report.conflicts += 1
                return
            account.created_in_ipa = True
            changes = self._changes(desired, current)
            if changes and await self.client.modify_user(uid, **changes):
                self.report.users_updated += 1
            if current.disabled and await self.client.enable_user(uid):
                self.report.users_enabled += 1
        if uid not in marker_members:
            await self.client.add_group_members(
                self.settings.user_group, users=[uid], strict=False
            )
            marker_members.add(uid)
        account.ssh_keys_hash = ssh_keys_digest(desired["ipasshpubkey"])
        self._mark(account, FreeIPAAccountState.ACTIVE, None)

    async def _disable(self, account: FreeIPAAccount) -> None:
        uid = account.uid_override or account.uid
        try:
            if await self.client.disable_user(uid):
                self.report.users_disabled += 1
            self._mark(account, FreeIPAAccountState.DISABLED, None)
        except FreeIPANotFound:
            self._mark(account, FreeIPAAccountState.DISABLED, "not in FreeIPA")
        except (FreeIPAUnavailable, FreeIPAAuthError):
            raise
        except FreeIPAError as exc:
            self._mark(account, FreeIPAAccountState.ERROR, str(exc))
            self.report.errors.append(f"user {account.user_id}: {exc}")

    def _mark(self, row, state, reason: Optional[str]) -> None:
        row.state = state.value
        row.reason = _clip(reason) if reason else None
        row.synced_at = _now()
        self.session.add(row)

    def _active_uid(self, user_id: int) -> Optional[str]:
        account = self.plan.accounts.get(user_id)
        if account is None or account.state != FreeIPAAccountState.ACTIVE.value:
            return None
        return account.uid_override or account.uid

    # ---- groups ---------------------------------------------------------

    async def _group(self, group_id: int) -> None:
        mapping = self.plan.group_maps.get(group_id)
        if mapping is None:
            return
        desired = {
            uid
            for uid in (
                self._active_uid(u) for u in self.plan.group_members.get(group_id, ())
            )
            if uid
        }
        try:
            group, created = await self.client.ensure_group(
                mapping.ipa_name, description=f"txwtf group {group_id}"
            )
            if created:
                mapping.created_in_ipa = True
                self.session.add(mapping)
            have = set(group.users)
            add = sorted(desired - have)
            remove = sorted((have - desired) & self._managed_uids())
            if add:
                await self.client.add_group_members(
                    mapping.ipa_name, users=add, strict=False
                )
            if remove:
                await self.client.remove_group_members(
                    mapping.ipa_name, users=remove, strict=False
                )
            if created or add or remove:
                self.report.groups_changed += 1
        except (FreeIPAUnavailable, FreeIPAAuthError):
            raise
        except FreeIPAError as exc:
            self.report.errors.append(f"group {group_id}: {exc}")

    # ---- machines -------------------------------------------------------

    def _machine_members(
        self, machine: Machine
    ) -> Tuple[Set[str], Set[str], Set[str], Set[str]]:
        """``(login users, login groups, sudo users, sudo groups)``."""
        login_users, login_groups, sudo_users, sudo_groups = set(), set(), set(), set()
        owner = self._active_uid(machine.owner_user_id)
        if owner:
            login_users.add(owner)
            sudo_users.add(owner)
        for grant in self.plan.grants.get(machine.id, []):
            if grant.user_id is not None:
                uid = self._active_uid(grant.user_id)
                if uid:
                    login_users.add(uid)
                    if grant.sudo:
                        sudo_users.add(uid)
            elif grant.group_id is not None:
                mapping = self.plan.group_maps.get(grant.group_id)
                if mapping:
                    login_groups.add(mapping.ipa_name)
                    if grant.sudo:
                        sudo_groups.add(mapping.ipa_name)
        return login_users, login_groups, sudo_users, sudo_groups

    async def _machine(self, machine_id: int) -> None:
        machine = self.plan.machines.get(machine_id)
        if machine is None:
            return
        name = self.settings.rule_name(machine.id)
        try:
            host = await self.client.get_host(machine.fqdn)
            if host is None:
                self._mark(
                    machine,
                    MachineState.ERROR,
                    "the host is not in FreeIPA; a new enrollment password re-creates it",
                )
                return
            changed = False
            if self.settings.hostgroup not in host.hostgroups:
                await self.client.add_hostgroup_members(
                    self.settings.hostgroup, hosts=[machine.fqdn], strict=False
                )
                changed = True
            users, groups, sudo_users, sudo_groups = self._machine_members(machine)

            hbac = await self.client.get_hbacrule(name)
            if hbac is None:
                hbac = await self.client.add_hbacrule(
                    name, description=f"{RULE_DESCRIPTION}{machine.id} ({machine.fqdn})"
                )
                changed = True
            changed |= await self._sync_rule(
                "hbacrule",
                name,
                {
                    "users": (set(hbac.users), users),
                    "groups": (set(hbac.groups), groups),
                    "hosts": (set(hbac.hosts), {machine.fqdn}),
                    "services": (set(hbac.services), set(MACHINE_HBAC_SERVICES)),
                },
            )
            if not hbac.enabled:
                changed |= await self.client.enable_hbacrule(name)

            sudo = await self.client.get_sudorule(name)
            if sudo is None:
                sudo = await self.client.add_sudorule(
                    name,
                    description=f"{RULE_DESCRIPTION}{machine.id} ({machine.fqdn})",
                    cmdcategory="all",
                    runasusercategory="all",
                    runasgroupcategory="all",
                )
                changed = True
            changed |= await self._sync_rule(
                "sudorule",
                name,
                {
                    "users": (set(sudo.users), sudo_users),
                    "groups": (set(sudo.groups), sudo_groups),
                    "hosts": (set(sudo.hosts), {machine.fqdn}),
                },
            )
            if SUDO_OPTION_NO_PASSWORD not in sudo.options:
                changed |= await self.client.add_sudorule_option(
                    name, SUDO_OPTION_NO_PASSWORD
                )

            if host.has_keytab:
                if machine.state != MachineState.ENROLLED.value:
                    machine.enrolled_at = _now()
                    changed = True
                self._mark(machine, MachineState.ENROLLED, None)
            else:
                self._mark(machine, MachineState.REGISTERED, None)
            if changed:
                self.report.machines_changed += 1
        except (FreeIPAUnavailable, FreeIPAAuthError):
            raise
        except FreeIPAError as exc:
            self._mark(machine, MachineState.ERROR, str(exc))
            self.report.errors.append(f"machine {machine.id}: {exc}")

    async def _sync_rule(
        self, prefix: str, name: str, parts: Dict[str, Tuple[Set[str], Set[str]]]
    ) -> bool:
        # Only txwtf-managed principals are removed; services only ever added.
        managed = {
            "users": self._managed_uids(),
            "groups": self._managed_groups(),
            "hosts": self._managed_hosts(),
            "services": set(),
        }
        add = {k: sorted(want - have) for k, (have, want) in parts.items()}
        remove = {
            k: sorted((have - want) & managed[k]) for k, (have, want) in parts.items()
        }
        changed = False
        if any(add.values()):
            await getattr(self.client, f"add_{prefix}_members")(
                name, strict=False, **{k: v for k, v in add.items() if v}
            )
            changed = True
        if any(remove.values()):
            await getattr(self.client, f"remove_{prefix}_members")(
                name, strict=False, **{k: v for k, v in remove.items() if v}
            )
            changed = True
        return changed

    async def _sweep_rules(self) -> None:
        """Delete the rules of machines txwtf no longer has."""
        pattern = re.compile(rf"^{re.escape(self.settings.name_prefix)}m(\d+)$")
        for finder, deleter in (
            (self.client.find_hbacrules, self.client.delete_hbacrule),
            (self.client.find_sudorules, self.client.delete_sudorule),
        ):
            for rule in await finder(f"{self.settings.name_prefix}m"):
                match = pattern.match(rule.cn)
                if not match or int(match.group(1)) in self.plan.machines:
                    continue
                # Only a rule still marked as txwtf's (find leaves the
                # description out, so read it).
                getter = (
                    self.client.get_hbacrule
                    if finder == self.client.find_hbacrules
                    else self.client.get_sudorule
                )
                full = await getter(rule.cn)
                if full is None or not full.description.startswith(RULE_DESCRIPTION):
                    continue
                if await deleter(rule.cn):
                    self.report.rules_removed += 1


ALLOW_ALL_WARNING = (
    "FreeIPA's allow_all HBAC rule is enabled: every FreeIPA user can log in to "
    "every enrolled host, so machine grants restrict nothing until an IPA admin "
    "disables it (ipa hbacrule-disable allow_all)."
)


# ---------------------------------------------------------------------------
# Machines, grants and mappings (the API's operations)
# ---------------------------------------------------------------------------


async def _require_active(session) -> SyncSettings:
    settings = await get_sync_settings(session)
    if not settings.config.enabled:
        raise FreeIPASyncError(
            ErrorCode.FreeIPADisabled, "The FreeIPA integration is off", 503
        )
    if not settings.config.configured:
        raise FreeIPASyncError(
            ErrorCode.FreeIPADisabled, "The FreeIPA integration is not configured", 503
        )
    return settings


def install_command(settings: SyncSettings, fqdn: str, otp: str, domain: str) -> str:
    parts = [
        "ipa-client-install --unattended --mkhomedir",
        f"--hostname={fqdn}",
        f"--server={settings.config.server}",
    ]
    if domain:
        parts.append(f"--domain={domain}")
    parts.append(f"--password='{otp}'")
    return " ".join(parts)


async def _ipa_domain(client: FreeIPAClient) -> str:
    try:
        result = await client.call("env", "domain")
    except FreeIPAError:
        return ""
    value = (result.get("result") or {}).get("domain")
    return value if isinstance(value, str) else ""


def validate_machine_name(name: str) -> str:
    label = (name or "").strip().lower()
    if not _LABEL_RE.match(label):
        raise FreeIPASyncError(
            ErrorCode.FreeIPARequestInvalid,
            "A machine name is one DNS label: 1-63 characters of a-z, 0-9 and '-',"
            " not starting or ending with '-'",
        )
    return label


async def register_machine(
    engine, owner_user_id: int, name: str, description: str = ""
) -> Dict[str, Any]:
    """Register a machine: a FreeIPA host with a one-time enrollment password,
    in the txwtf host group, with its HBAC and sudo rules (D7).

    The password is in the result and nowhere else: txwtf does not store it
    and FreeIPA keeps only its hash.
    """
    label = validate_machine_name(name)
    description = (description or "").strip()[:255]
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        settings = await _require_active(session)
        if not settings.host_domain:
            raise FreeIPASyncError(
                ErrorCode.FreeIPADisabled,
                "freeipa.host_domain is not set, so machines can't be named",
                503,
            )
        owner = await session.get(User, owner_user_id)
        if owner is None or _excluded(owner, settings) or not owner.enabled:
            raise FreeIPASyncError(
                ErrorCode.FreeIPARequestInvalid, "This account can't own a machine", 403
            )
        fqdn = f"{label}.{settings.host_domain}"
        if len(fqdn) > 253:
            raise FreeIPASyncError(
                ErrorCode.FreeIPARequestInvalid, "The name is too long"
            )
        taken = (
            await session.exec(select(Machine).where(Machine.fqdn == fqdn))
        ).first()
        if taken is not None:
            raise FreeIPASyncError(
                ErrorCode.FreeIPAConflict, f"{fqdn} is already registered", 409
            )
        machine = Machine(
            name=label, fqdn=fqdn, owner_user_id=owner_user_id, description=description
        )
        session.add(machine)
        await session.commit()
        await session.refresh(machine)
        machine_id = machine.id

    try:
        async with make_client(settings.config) as client:
            try:
                _, otp = await client.add_host(
                    fqdn,
                    description=f"txwtf machine {machine_id} owned by {owner.username}",
                    userclass=[settings.user_class],
                )
            except FreeIPADuplicate:
                raise FreeIPASyncError(
                    ErrorCode.FreeIPAConflict, f"{fqdn} is already a FreeIPA host", 409
                )
            domain = await _ipa_domain(client)
    except BaseException:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            row = await session.get(Machine, machine_id)
            if row is not None:
                await session.delete(row)
                await session.commit()
        raise

    report = await reconcile(engine, machine_ids=[machine_id])
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        machine = await session.get(Machine, machine_id)
        settings = await get_sync_settings(session)
        allow_all = await _allow_all_enabled(settings)
    warnings = list(report.warnings)
    if allow_all:
        warnings.append(ALLOW_ALL_WARNING)
    return {
        "machine": machine,
        "otp": otp,
        "install_command": install_command(settings, fqdn, otp, domain),
        "warnings": warnings,
        "sync": report.as_dict(),
    }


async def _allow_all_enabled(settings: SyncSettings) -> Optional[bool]:
    try:
        async with make_client(settings.config) as client:
            rule = await client.get_hbacrule("allow_all")
    except FreeIPAError:
        return None
    return bool(rule and rule.enabled)


async def reset_machine_otp(engine, machine_id: int, *, admin: bool) -> Dict[str, Any]:
    """A new enrollment password. Only while the machine is not enrolled,
    unless ``admin``: then the host's keytab is removed first, so the machine
    must enroll again. Re-creates a host that went missing in FreeIPA."""
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        settings = await _require_active(session)
        machine = await session.get(Machine, machine_id)
        if machine is None:
            raise FreeIPASyncError(
                ErrorCode.FreeIPAObjectNotFound, "No such machine", 404
            )
        owner = await session.get(User, machine.owner_user_id)
    async with make_client(settings.config) as client:
        host = await client.get_host(machine.fqdn)
        if host is None:
            _, otp = await client.add_host(
                machine.fqdn,
                description=f"txwtf machine {machine.id} owned by "
                f"{owner.username if owner else machine.owner_user_id}",
                userclass=[settings.user_class],
            )
        else:
            if host.has_keytab:
                if not admin:
                    raise FreeIPASyncError(
                        ErrorCode.MachineEnrolled,
                        "The machine is enrolled; ask an admin to reset it",
                        409,
                    )
                await client.disable_host(machine.fqdn)
            otp = await client.reset_host_otp(machine.fqdn)
        domain = await _ipa_domain(client)
    report = await reconcile(engine, machine_ids=[machine_id])
    return {
        "otp": otp,
        "install_command": install_command(settings, machine.fqdn, otp, domain),
        "sync": report.as_dict(),
    }


async def delete_machine(engine, machine_id: int) -> "Report":
    """Remove the machine's rules and host from FreeIPA, then its records."""
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        settings = await _require_active(session)
        machine = await session.get(Machine, machine_id)
        if machine is None:
            raise FreeIPASyncError(
                ErrorCode.FreeIPAObjectNotFound, "No such machine", 404
            )
        fqdn = machine.fqdn
        grants = (
            await session.exec(
                select(MachineGrant).where(MachineGrant.machine_id == machine_id)
            )
        ).all()
        affected_users = {machine.owner_user_id} | {
            g.user_id for g in grants if g.user_id
        }
        affected_groups = {g.group_id for g in grants if g.group_id}
        for gid in affected_groups:
            affected_users |= await _members_of(session, gid)
    name = settings.rule_name(machine_id)
    async with make_client(settings.config) as client:
        await client.delete_hbacrule(name)
        await client.delete_sudorule(name)
        await client.delete_host(fqdn)
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        for grant in (
            await session.exec(
                select(MachineGrant).where(MachineGrant.machine_id == machine_id)
            )
        ).all():
            await session.delete(grant)
        machine = await session.get(Machine, machine_id)
        if machine is not None:
            await session.delete(machine)
        await session.commit()
        for gid in affected_groups:
            await _drop_implicit_map(session, settings, gid)
    return await reconcile(engine, user_ids=affected_users, group_ids=affected_groups)


async def _ipa_group_name(session, settings: SyncSettings, group: Group) -> str:
    base = re.sub(r"[^a-z0-9_.-]", "-", group.name.lower()).strip("-.") or "group"
    name = f"{settings.name_prefix}{base}"[:255]
    taken = (
        await session.exec(
            select(FreeIPAGroupMap).where(FreeIPAGroupMap.ipa_name == name)
        )
    ).first()
    if taken is not None and taken.group_id != group.id:
        name = f"{name[:240]}-{group.id}"
    return name


def _check_ipa_group_name(settings: SyncSettings, name: str) -> str:
    name = (name or "").strip().lower()
    if not name.startswith(settings.name_prefix) or not _GROUP_NAME_RE.match(name):
        raise FreeIPASyncError(
            ErrorCode.FreeIPARequestInvalid,
            f"An IPA group name starts with {settings.name_prefix!r} and holds only"
            " a-z, 0-9, '_', '.', '-'",
        )
    if name in (settings.user_group,):
        raise FreeIPASyncError(
            ErrorCode.FreeIPARequestInvalid, "That name is txwtf's own"
        )
    return name


async def map_group(
    engine, group_id: int, *, ipa_name: Optional[str] = None, by_user_id: int
) -> Tuple[FreeIPAGroupMap, "Report"]:
    """Push a txwtf group's membership to a FreeIPA group (D5)."""
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        settings = await _require_active(session)
        group = await session.get(Group, group_id)
        if group is None:
            raise FreeIPASyncError(
                ErrorCode.FreeIPAObjectNotFound, "No such group", 404
            )
        name = (
            _check_ipa_group_name(settings, ipa_name)
            if ipa_name
            else await _ipa_group_name(session, settings, group)
        )
        clash = (
            await session.exec(
                select(FreeIPAGroupMap).where(FreeIPAGroupMap.ipa_name == name)
            )
        ).first()
        if clash is not None and clash.group_id != group_id:
            raise FreeIPASyncError(
                ErrorCode.FreeIPAConflict, f"{name} is mapped to another group", 409
            )
        mapping = (
            await session.exec(
                select(FreeIPAGroupMap).where(FreeIPAGroupMap.group_id == group_id)
            )
        ).first()
        if mapping is None:
            mapping = FreeIPAGroupMap(
                group_id=group_id, ipa_name=name, created_by=by_user_id
            )
        elif mapping.ipa_name != name:
            raise FreeIPASyncError(
                ErrorCode.FreeIPAConflict,
                f"The group is already mapped to {mapping.ipa_name}; unmap it first",
                409,
            )
        mapping.implicit = False
        session.add(mapping)
        await session.commit()
        await session.refresh(mapping)
    return mapping, await reconcile(engine, group_ids=[group_id])


async def unmap_group(engine, group_id: int) -> "Report":
    """Stop pushing a group. Its IPA group is deleted unless a machine grant
    still names the txwtf group (then the mapping becomes implicit)."""
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        settings = await _require_active(session)
        mapping = (
            await session.exec(
                select(FreeIPAGroupMap).where(FreeIPAGroupMap.group_id == group_id)
            )
        ).first()
        if mapping is None:
            raise FreeIPASyncError(
                ErrorCode.FreeIPAObjectNotFound, "The group is not mapped", 404
            )
        granted = (
            await session.exec(
                select(MachineGrant).where(MachineGrant.group_id == group_id)
            )
        ).first()
        members = await _members_of(session, group_id)
        if granted is not None:
            mapping.implicit = True
            session.add(mapping)
            await session.commit()
            return Report(reason="still named by a machine grant")
        ipa_name, created = mapping.ipa_name, mapping.created_in_ipa
        managed = await _managed_uids(session)
        await session.delete(mapping)
        await session.commit()
    async with make_client(settings.config) as client:
        await _release_group(client, ipa_name, created, managed)
    return await reconcile(engine, user_ids=members)


async def _managed_uids(session) -> Set[str]:
    rows = (await session.exec(select(FreeIPAAccount))).all()
    return {a.uid_override or a.uid for a in rows if a.created_in_ipa or a.linked}


async def _release_group(client, ipa_name: str, created: bool, managed: Set[str]):
    """Stop managing an IPA group: delete it if txwtf made it; otherwise take
    out only the txwtf-managed members txwtf put there, and leave the rest."""
    if created:
        await client.delete_group(ipa_name)
        return
    group = await client.get_group(ipa_name)
    if group is None:
        return
    ours = sorted(set(group.users) & managed)
    if ours:
        await client.remove_group_members(ipa_name, users=ours, strict=False)


async def _members_of(session, group_id: int) -> Set[int]:
    rows = (
        await session.exec(
            select(GroupAssociation).where(GroupAssociation.group_id == group_id)
        )
    ).all()
    return {ga.user_id for ga in rows}


async def _drop_implicit_map(session, settings: SyncSettings, group_id: int) -> None:
    mapping = (
        await session.exec(
            select(FreeIPAGroupMap).where(FreeIPAGroupMap.group_id == group_id)
        )
    ).first()
    if mapping is None or not mapping.implicit:
        return
    still = (
        await session.exec(
            select(MachineGrant).where(MachineGrant.group_id == group_id)
        )
    ).first()
    if still is not None:
        return
    ipa_name, created = mapping.ipa_name, mapping.created_in_ipa
    managed = await _managed_uids(session)
    await session.delete(mapping)
    await session.commit()
    try:
        async with make_client(settings.config) as client:
            await _release_group(client, ipa_name, created, managed)
    except FreeIPAError as exc:
        logger.warning("Could not release IPA group %s: %s", ipa_name, exc)


async def add_grant(
    engine,
    machine_id: int,
    *,
    user_id: Optional[int] = None,
    group_id: Optional[int] = None,
    sudo: bool = False,
    by_user_id: int,
) -> Tuple[MachineGrant, "Report"]:
    """Give a user or a group access to a machine (D7)."""
    if (user_id is None) == (group_id is None):
        raise FreeIPASyncError(
            ErrorCode.FreeIPARequestInvalid, "A grant names one user or one group"
        )
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        settings = await _require_active(session)
        machine = await session.get(Machine, machine_id)
        if machine is None:
            raise FreeIPASyncError(
                ErrorCode.FreeIPAObjectNotFound, "No such machine", 404
            )
        if user_id is not None:
            user = await session.get(User, user_id)
            if user is None:
                raise FreeIPASyncError(
                    ErrorCode.FreeIPARequestInvalid, "No such user", 404
                )
            why = _excluded(user, settings)
            if why:
                raise FreeIPASyncError(
                    ErrorCode.FreeIPARequestInvalid, f"Can't grant access to a {why}"
                )
            if user_id == machine.owner_user_id:
                raise FreeIPASyncError(
                    ErrorCode.FreeIPARequestInvalid, "The owner already has access"
                )
            existing = (
                await session.exec(
                    select(MachineGrant)
                    .where(MachineGrant.machine_id == machine_id)
                    .where(MachineGrant.user_id == user_id)
                )
            ).first()
        else:
            group = await session.get(Group, group_id)
            if group is None:
                raise FreeIPASyncError(
                    ErrorCode.FreeIPAObjectNotFound, "No such group", 404
                )
            from txwtf.core.mkt import ESCROW_GROUP_NAME

            if group.name == ESCROW_GROUP_NAME:
                raise FreeIPASyncError(
                    ErrorCode.FreeIPARequestInvalid, "That group is internal"
                )
            existing = (
                await session.exec(
                    select(MachineGrant)
                    .where(MachineGrant.machine_id == machine_id)
                    .where(MachineGrant.group_id == group_id)
                )
            ).first()
            mapping = (
                await session.exec(
                    select(FreeIPAGroupMap).where(FreeIPAGroupMap.group_id == group_id)
                )
            ).first()
            if mapping is None:
                session.add(
                    FreeIPAGroupMap(
                        group_id=group_id,
                        ipa_name=await _ipa_group_name(session, settings, group),
                        implicit=True,
                        created_by=by_user_id,
                    )
                )
        grant = existing or MachineGrant(
            machine_id=machine_id,
            user_id=user_id,
            group_id=group_id,
            granted_by=by_user_id,
        )
        grant.sudo = bool(sudo)
        session.add(grant)
        await session.commit()
        await session.refresh(grant)
    report = await reconcile(
        engine,
        machine_ids=[machine_id],
        user_ids=[user_id] if user_id else [],
        group_ids=[group_id] if group_id else [],
    )
    return grant, report


async def remove_grant(engine, machine_id: int, grant_id: int) -> "Report":
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        settings = await _require_active(session)
        grant = await session.get(MachineGrant, grant_id)
        if grant is None or grant.machine_id != machine_id:
            raise FreeIPASyncError(
                ErrorCode.FreeIPAObjectNotFound, "No such grant", 404
            )
        user_id, group_id = grant.user_id, grant.group_id
        # Who may lose access: once the mapping goes, the plan no longer
        # lists a group's members, so name them now.
        affected = {user_id} if user_id else set()
        if group_id is not None:
            affected |= await _members_of(session, group_id)
        await session.delete(grant)
        await session.commit()
        if group_id is not None:
            await _drop_implicit_map(session, settings, group_id)
    return await reconcile(
        engine,
        machine_ids=[machine_id],
        user_ids=affected,
        group_ids=[group_id] if group_id else [],
    )


async def link_account(
    engine, user_id: int, uid: str
) -> Tuple[FreeIPAAccount, "Report"]:
    """Adopt an existing FreeIPA account for a txwtf user (D4). From then on
    txwtf manages it like one it created."""
    uid = (uid or "").strip().lower()
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        settings = await _require_active(session)
        user = await session.get(User, user_id)
        if user is None:
            raise FreeIPASyncError(ErrorCode.FreeIPARequestInvalid, "No such user", 404)
        if not _UID_RE.match(uid):
            raise FreeIPASyncError(ErrorCode.FreeIPARequestInvalid, "Not a valid uid")
        holder = (
            await session.exec(select(FreeIPAAccount).where(FreeIPAAccount.uid == uid))
        ).first()
        if holder is not None and holder.user_id != user_id:
            raise FreeIPASyncError(
                ErrorCode.FreeIPAConflict,
                f"{uid} already belongs to txwtf user {holder.user_id}",
                409,
            )
    async with make_client(settings.config) as client:
        if await client.get_user(uid) is None:
            raise FreeIPASyncError(
                ErrorCode.FreeIPARequestInvalid, f"FreeIPA has no user {uid!r}", 404
            )
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        account = (
            await session.exec(
                select(FreeIPAAccount).where(FreeIPAAccount.user_id == user_id)
            )
        ).first() or FreeIPAAccount(user_id=user_id, uid=uid)
        account.uid = uid
        account.uid_override = None
        account.linked = True
        account.created_in_ipa = True
        account.state = FreeIPAAccountState.PENDING.value
        account.reason = None
        session.add(account)
        await session.commit()
        await session.refresh(account)
    report = await reconcile(engine, user_ids=[user_id])
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        account = await session.get(FreeIPAAccount, account.id)
    return account, report


async def set_uid_override(
    engine, user_id: int, uid: str
) -> Tuple[FreeIPAAccount, "Report"]:
    """Push a user under a uid of an admin's choosing (resolves a conflict).
    Only before txwtf has created the account in FreeIPA."""
    uid = (uid or "").strip().lower()
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        settings = await _require_active(session)
        problem = uid_problem(uid, settings.max_uid_length)
        if problem:
            raise FreeIPASyncError(ErrorCode.FreeIPARequestInvalid, problem)
        user = await session.get(User, user_id)
        if user is None:
            raise FreeIPASyncError(ErrorCode.FreeIPARequestInvalid, "No such user", 404)
        holder = (
            await session.exec(select(FreeIPAAccount).where(FreeIPAAccount.uid == uid))
        ).first()
        if holder is not None and holder.user_id != user_id:
            raise FreeIPASyncError(
                ErrorCode.FreeIPAConflict,
                f"{uid} already belongs to txwtf user {holder.user_id}",
                409,
            )
        account = (
            await session.exec(
                select(FreeIPAAccount).where(FreeIPAAccount.user_id == user_id)
            )
        ).first()
        if account is not None and account.created_in_ipa:
            raise FreeIPASyncError(
                ErrorCode.FreeIPAConflict,
                "The account already exists in FreeIPA under "
                f"{account.uid_override or account.uid}",
                409,
            )
        account = account or FreeIPAAccount(user_id=user_id, uid=uid)
        account.uid = uid
        account.uid_override = None
        account.state = FreeIPAAccountState.PENDING.value
        account.reason = None
        session.add(account)
        await session.commit()
        await session.refresh(account)
    report = await reconcile(engine, user_ids=[user_id])
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        account = await session.get(FreeIPAAccount, account.id)
    return account, report


async def status(engine, job=None) -> Dict[str, Any]:
    """The integration's state for the admin view: settings (no password),
    the server's answer, allow_all, counts by state, and the job."""
    from sqlalchemy import func

    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        settings = await get_sync_settings(session)
        counts = {
            state: n
            for state, n in (
                await session.exec(
                    select(FreeIPAAccount.state, func.count()).group_by(
                        FreeIPAAccount.state
                    )
                )
            ).all()
        }
        machines = {
            state: n
            for state, n in (
                await session.exec(
                    select(Machine.state, func.count()).group_by(Machine.state)
                )
            ).all()
        }
    out: Dict[str, Any] = {
        "settings": settings.public(),
        "accounts": counts,
        "machines": machines,
        "server": None,
        "allow_all_enabled": None,
        "warnings": [],
        "job": job.status() if job is not None else None,
    }
    if settings.active:
        async with make_client(settings.config) as client:
            out["server"] = await client.health_check()
            if out["server"]["ok"]:
                try:
                    rule = await client.get_hbacrule("allow_all")
                    out["allow_all_enabled"] = bool(rule and rule.enabled)
                except FreeIPAError:
                    pass
    if out["allow_all_enabled"]:
        out["warnings"].append(ALLOW_ALL_WARNING)
    if settings.config.enabled and not settings.host_domain:
        out["warnings"].append(
            "freeipa.host_domain is not set: machines can't register"
        )
    return out


# ---------------------------------------------------------------------------
# Change hooks: reconcile what a commit changed
# ---------------------------------------------------------------------------


class ChangeQueue:
    """Collects the users, groups and machines committed changes touch and
    reconciles them a moment later, coalesced.

    :func:`install_change_hooks` feeds it from SQLAlchemy's session events, so
    every path that changes a membership, a user, a key or a grant is covered
    without each one calling in. Nothing happens while the integration is
    off: the reconcile returns at once. The periodic job is the backstop for
    anything missed (a crash between commit and run, another worker's change).
    """

    def __init__(self, engine, delay_seconds: float = 2.0):
        self.engine = engine
        self.delay_seconds = delay_seconds
        self.users: Set[int] = set()
        self.groups: Set[int] = set()
        self.machines: Set[int] = set()
        self._task: Optional[asyncio.Task] = None
        self._closed = False
        self.runs = 0

    def notify(self, users=(), groups=(), machines=()) -> None:
        if self._closed:
            return
        self.users |= set(users)
        self.groups |= set(groups)
        self.machines |= set(machines)
        if not (self.users or self.groups or self.machines):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._run())

    async def _run(self) -> None:
        await asyncio.sleep(self.delay_seconds)
        users, groups, machines = self.users, self.groups, self.machines
        self.users, self.groups, self.machines = set(), set(), set()
        try:
            await reconcile(
                self.engine, user_ids=users, group_ids=groups, machine_ids=machines
            )
            self.runs += 1
        except Exception:
            logger.exception("FreeIPA change sync failed; the periodic job retries")

    async def drain(self) -> None:
        """Wait for a scheduled run (tests, shutdown)."""
        while self._task is not None and not self._task.done():
            await self._task

    async def close(self) -> None:
        self._closed = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass


_queue: Optional[ChangeQueue] = None


def get_change_queue() -> Optional[ChangeQueue]:
    return _queue


#: The User attributes FreeIPA holds a copy of (or that decide eligibility).
#: Anything else (accessed_time on every request, say) is not a change here.
_USER_FIELDS = ("enabled", "name", "email", "email_verified", "username", "is_guest")


def _user_changed(user: User) -> bool:
    from sqlalchemy import inspect

    state = inspect(user)
    return any(state.attrs[name].history.has_changes() for name in _USER_FIELDS)


def _collect(session, flush_context) -> None:
    if _queue is None:
        return
    pending = session.info.setdefault("freeipa_changes", ([], [], []))
    users, groups, _machines = pending
    for obj in list(session.new) + list(session.deleted):
        if isinstance(obj, GroupAssociation):
            users.append(obj.user_id)
            groups.append(obj.group_id)
        elif isinstance(obj, UserSSHKey):
            users.append(obj.user_id)
    for obj in session.dirty:
        if isinstance(obj, User) and obj.id is not None and _user_changed(obj):
            users.append(obj.id)
        elif isinstance(obj, GroupAssociation):
            users.append(obj.user_id)
            groups.append(obj.group_id)
    # Machines and grants change only through this module's functions, which
    # reconcile themselves.


def _flush_changes(session) -> None:
    pending = session.info.pop("freeipa_changes", None)
    if pending and _queue is not None:
        users, groups, machines = pending
        _queue.notify(users=users, groups=groups, machines=machines)


def _rollback(session) -> None:
    session.info.pop("freeipa_changes", None)


def install_change_hooks(engine, delay_seconds: float = 2.0) -> ChangeQueue:
    """Start feeding a :class:`ChangeQueue` from committed changes."""
    from sqlalchemy.orm import Session

    global _queue
    _queue = ChangeQueue(engine, delay_seconds=delay_seconds)
    if not event.contains(Session, "after_flush", _collect):
        event.listen(Session, "after_flush", _collect)
        event.listen(Session, "after_commit", _flush_changes)
        event.listen(Session, "after_rollback", _rollback)
    return _queue


async def remove_change_hooks() -> None:
    from sqlalchemy.orm import Session

    global _queue
    queue, _queue = _queue, None
    if event.contains(Session, "after_flush", _collect):
        event.remove(Session, "after_flush", _collect)
        event.remove(Session, "after_commit", _flush_changes)
        event.remove(Session, "after_rollback", _rollback)
    if queue is not None:
        await queue.close()


# ---------------------------------------------------------------------------
# SSH keys
# ---------------------------------------------------------------------------


async def list_ssh_keys(session, user_id: int) -> List[UserSSHKey]:
    return list(
        (
            await session.exec(
                select(UserSSHKey)
                .where(UserSSHKey.user_id == user_id)
                .order_by(UserSSHKey.id)
            )
        ).all()
    )


async def add_ssh_key(session, user_id: int, text: str) -> UserSSHKey:
    """Parse and store a key (txwtf.core.ssh_keys). ValueError says why not."""
    from txwtf.core.ssh_keys import MAX_KEYS_PER_USER, parse_public_key

    parsed = parse_public_key(text)
    keys = await list_ssh_keys(session, user_id)
    if any(k.fingerprint == parsed.fingerprint for k in keys):
        raise ValueError("That key is already on your profile")
    if len(keys) >= MAX_KEYS_PER_USER:
        raise ValueError(f"At most {MAX_KEYS_PER_USER} keys")
    key = UserSSHKey(
        user_id=user_id,
        key_type=parsed.key_type,
        key_data=parsed.key_data,
        comment=parsed.comment,
        fingerprint=parsed.fingerprint,
        bits=parsed.bits,
    )
    session.add(key)
    await session.commit()
    await session.refresh(key)
    return key


async def remove_ssh_key(session, user_id: int, key_id: int) -> bool:
    key = await session.get(UserSSHKey, key_id)
    if key is None or key.user_id != user_id:
        return False
    await session.delete(key)
    await session.commit()
    return True
