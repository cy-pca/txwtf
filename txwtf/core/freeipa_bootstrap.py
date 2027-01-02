"""
Set txwtf up in a FreeIPA domain: the runbook in docs/FREEIPA.md, as code.

F3 of docs/roadmap/FREEIPA_INTEGRATION.md. Given an IPA admin's credentials
once, :func:`bootstrap_service_account` makes everything txwtf needs on the
FreeIPA side and is safe to run again (it converges):

1. the user ``txwtf-sync`` (no shell use; it only calls the API);
2. the role ``txwtf sync`` with the six privileges the sync needs, and the
   user in it;
3. the group ``txwtf-service-accounts`` with a password policy whose
   ``maxlife`` is 0, since the default policy expires passwords after 90 days
   and refuses a later expiry date;
4. a password the account sets itself: an admin sets a random temporary one,
   which FreeIPA marks expired at first use, and the account replaces it at
   once through ``/ipa/session/change_password``; then its expiry moves to
   2099;
5. a check that the account signs in and is who it should be.

The admin credentials are used for this and nothing else, and never stored.
:func:`read_connection` reads the directory ``freeipa-vm connection`` writes
(cy-pca/cvcpkg recipes/freeipa-server-vm), so a deployment made with it is one
command away from txwtf's settings (``txwtf freeipa bootstrap``).
"""

from __future__ import annotations

import os
import secrets
import shlex
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from txwtf.core.freeipa import (
    DEFAULT_USERNAME,
    FreeIPAClient,
    FreeIPAConfig,
    FreeIPADuplicate,
    FreeIPAError,
    FreeIPANotFound,
    FreeIPAValidationError,
    MemberResult,
)

SYNC_ROLE = "txwtf sync"
SYNC_PRIVILEGES = (
    "User Administrators",
    "Group Administrators",
    "Host Administrators",
    "Host Group Administrators",
    "HBAC Administrator",
    "Sudo Administrator",
)
SERVICE_GROUP = "txwtf-service-accounts"
PASSWORD_EXPIRATION = "20991231000000Z"

#: Tests set this to a ``FakeFreeIPA().transport()``; None means the network.
_transport = None


def set_transport(transport) -> None:
    global _transport
    _transport = transport


@dataclass
class BootstrapResult:
    username: str
    password: str = field(repr=False)
    steps: List[str] = field(default_factory=list)


def new_password() -> str:
    return secrets.token_urlsafe(32)


async def _ignore_duplicate(coro) -> bool:
    """Run an add; False when the entry already existed."""
    try:
        await coro
    except FreeIPADuplicate:
        return False
    return True


async def _ensure_pwpolicy(admin: FreeIPAClient, group: str) -> str:
    try:
        await admin.call("pwpolicy_show", group)
        return "kept"
    except FreeIPANotFound:
        pass
    # Priorities are unique across a domain's policies; take the first free one.
    for priority in range(10, 100):
        try:
            await admin.call(
                "pwpolicy_add", group, krbmaxpwdlife=0, cospriority=priority
            )
            return f"added (priority {priority})"
        except FreeIPAValidationError as exc:
            if "priority" not in exc.message:
                raise
    raise FreeIPAError("no free password policy priority between 10 and 99")


async def bootstrap_service_account(
    admin_config: FreeIPAConfig,
    *,
    username: str = DEFAULT_USERNAME,
    role: str = SYNC_ROLE,
    group: str = SERVICE_GROUP,
    password: Optional[str] = None,
    transport=None,
) -> BootstrapResult:
    """Make (or bring up to date) txwtf's service account and give it a fresh
    password, returned in the result and nowhere else."""
    transport = transport if transport is not None else _transport
    final = password or new_password()
    result = BootstrapResult(username=username, password=final)
    steps = result.steps
    async with FreeIPAClient(admin_config, transport=transport) as admin:
        made = await _ignore_duplicate(
            admin.add_user(username, first="txwtf", last="sync")
        )
        steps.append(f"user {username}: {'added' if made else 'kept'}")
        made = await _ignore_duplicate(
            admin.call(
                "role_add",
                role,
                description="txwtf pushes users, groups, hosts, HBAC and sudo rules",
            )
        )
        steps.append(f"role {role!r}: {'added' if made else 'kept'}")
        res = MemberResult.from_result(
            await admin.call(
                "role_add_privilege", role, privilege=list(SYNC_PRIVILEGES)
            )
        )
        if res.errors():
            raise FreeIPAError(f"role {role!r}: privileges refused: {res.errors()}")
        res = MemberResult.from_result(
            await admin.call("role_add_member", role, user=[username])
        )
        if res.errors():
            raise FreeIPAError(f"role {role!r}: {username} refused: {res.errors()}")
        steps.append(f"role {role!r}: {len(SYNC_PRIVILEGES)} privileges, {username}")
        _, made = await admin.ensure_group(
            group, description="Service accounts", posix=False
        )
        await admin.add_group_members(group, users=[username], strict=True)
        steps.append(f"group {group}: {'added' if made else 'kept'}, {username} in it")
        steps.append(f"password policy {group}: {await _ensure_pwpolicy(admin, group)}")

        temporary = new_password()
        await admin.call("passwd", username, temporary)
    async with FreeIPAClient(admin_config, transport=transport) as anon:
        await anon.change_password(username, temporary, final)
    async with FreeIPAClient(admin_config, transport=transport) as admin:
        await admin.modify_user(username, krbpasswordexpiration=PASSWORD_EXPIRATION)
    steps.append(f"password: set by {username} itself, expires {PASSWORD_EXPIRATION}")

    account = FreeIPAConfig(
        enabled=True,
        server=admin_config.server,
        address=admin_config.address,
        username=username,
        password=final,
        ca_file=admin_config.ca_file,
        timeout_seconds=admin_config.timeout_seconds,
    )
    async with FreeIPAClient(account, transport=transport) as client:
        who = await client.whoami()
    if (who.get("arguments") or [None])[0] != username:
        raise FreeIPAError(f"signed in as {who.get('arguments')}, not {username}")
    steps.append(f"signed in as {username}")
    return result


def read_connection(directory: str) -> Dict[str, str]:
    """The ``freeipa.env`` of a ``freeipa-vm connection`` directory, as a
    dict, with ``IPA_CA_CERT`` defaulting to the ``ca.crt`` beside it."""
    path = os.path.join(directory, "freeipa.env")
    values: Dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, raw = line.partition("=")
            parts = shlex.split(raw, posix=True)
            values[key.strip()] = " ".join(parts)
    ca = os.path.join(directory, "ca.crt")
    if os.path.exists(ca):
        values.setdefault("IPA_CA_CERT", ca)
        if not os.path.exists(values["IPA_CA_CERT"]):
            values["IPA_CA_CERT"] = ca
    return values


def connection_settings(values: Dict[str, str]) -> Dict[str, str]:
    """txwtf's ``freeipa.*`` settings from a ``freeipa-vm connection``: the
    first server, dialled by its address (its name may not resolve on the
    txwtf host), its CA, and machines in the IPA domain itself."""
    servers = (values.get("IPA_SERVERS") or "").split()
    ips = (values.get("IPA_SERVER_IPS") or "").split()
    if not servers:
        raise ValueError("the connection names no IPA server (IPA_SERVERS)")
    out = {"server": servers[0].lower()}
    if ips:
        out["address"] = f"{ips[0]}:443"
    if values.get("IPA_CA_CERT"):
        out["ca_file"] = os.path.abspath(values["IPA_CA_CERT"])
    if values.get("IPA_DOMAIN"):
        out["host_domain"] = values["IPA_DOMAIN"].lower()
    return out
