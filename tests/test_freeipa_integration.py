"""
txwtf.core.freeipa against a real FreeIPA server.

Skipped unless ``TXWTF_TEST_FREEIPA_SERVER`` is set. ``scripts/freeipa-test-
server.sh start`` runs one in a container and prints the variables:

    TXWTF_TEST_FREEIPA_SERVER          the server's name
    TXWTF_TEST_FREEIPA_ADDRESS         host:port to dial (optional)
    TXWTF_TEST_FREEIPA_CA_FILE         the IPA CA certificate
    TXWTF_TEST_FREEIPA_ADMIN_PASSWORD  the admin password

The first fixture sets up the ``txwtf-sync`` service account the way the
runbook in docs/roadmap/FREEIPA_INTEGRATION.md does (role, password the
account sets itself, a non-expiring password policy), and every test then
runs as that account, so a privilege the role lacks fails here. Names carry a
per-run suffix, so the tests can rerun against the same server.
"""

from __future__ import annotations

import os
import secrets
import ssl

import httpx
import pytest

from txwtf.core.freeipa import (
    API_VERSION,
    FreeIPAAccessDenied,
    FreeIPAAuthError,
    FreeIPAClient,
    FreeIPAConfig,
    FreeIPADuplicate,
    FreeIPAError,
    FreeIPAMemberError,
    FreeIPANotFound,
)

SERVER = os.environ.get("TXWTF_TEST_FREEIPA_SERVER", "")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.freeipa,
    pytest.mark.skipif(
        not SERVER, reason="TXWTF_TEST_FREEIPA_SERVER not set; no FreeIPA to test"
    ),
]

SYNC_USER = "txwtf-sync"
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
RUN = secrets.token_hex(3)
KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
    " it@txwtf"
)


def _config(username: str, password: str) -> FreeIPAConfig:
    return FreeIPAConfig(
        enabled=True,
        server=SERVER,
        address=os.environ.get("TXWTF_TEST_FREEIPA_ADDRESS", ""),
        username=username,
        password=password,
        ca_file=os.environ.get("TXWTF_TEST_FREEIPA_CA_FILE", ""),
    )


def admin_config() -> FreeIPAConfig:
    return _config("admin", os.environ["TXWTF_TEST_FREEIPA_ADMIN_PASSWORD"])


async def _ignore(coro, *errors):
    try:
        return await coro
    except errors or (FreeIPADuplicate,):
        return None


async def _change_own_password(config: FreeIPAConfig, old: str, new: str) -> None:
    """What the runbook has the account do once: replace the expired,
    admin-set password with its own (FreeIPA's /ipa/session/change_password)."""
    ctx = ssl.create_default_context(cafile=config.ca_file or None)
    headers = {"Referer": config.referer, "Accept": "text/plain"}
    if config.address:
        headers["Host"] = config.server
    async with httpx.AsyncClient(base_url=config.base_url, verify=ctx) as http:
        resp = await http.post(
            "/ipa/session/change_password",
            data={"user": config.username, "old_password": old, "new_password": new},
            headers=headers,
            extensions={"sni_hostname": config.server} if config.address else {},
        )
    assert resp.status_code == 200
    assert resp.headers.get("X-IPA-Pwchange-Result") == "ok", resp.headers


async def _provision_sync_account() -> FreeIPAConfig:
    password = secrets.token_urlsafe(24)
    temporary = secrets.token_urlsafe(18)
    async with FreeIPAClient(admin_config()) as admin:
        await _ignore(admin.add_user(SYNC_USER, first="txwtf", last="sync"))
        await _ignore(
            admin.call(
                "role_add",
                SYNC_ROLE,
                description="txwtf pushes users, groups, hosts, HBAC and sudo rules",
            )
        )
        await admin.call(
            "role_add_privilege", SYNC_ROLE, privilege=list(SYNC_PRIVILEGES)
        )
        await admin.call("role_add_member", SYNC_ROLE, user=[SYNC_USER])
        await admin.ensure_group(
            SERVICE_GROUP, description="Service accounts", posix=False
        )
        await admin.add_group_members(SERVICE_GROUP, users=[SYNC_USER], strict=False)
        try:
            await admin.call("pwpolicy_show", SERVICE_GROUP)
        except FreeIPANotFound:
            # A rerun finds it: pwpolicy_add then answers a priority clash.
            await admin.call(
                "pwpolicy_add", SERVICE_GROUP, krbmaxpwdlife=0, cospriority=10
            )
        await admin.call("passwd", SYNC_USER, temporary)

    config = _config(SYNC_USER, temporary)
    async with FreeIPAClient(config) as first:
        with pytest.raises(FreeIPAAuthError) as info:
            await first.ping()
    assert info.value.reason == "password-expired"
    await _change_own_password(config, temporary, password)

    async with FreeIPAClient(admin_config()) as admin:
        await admin.modify_user(SYNC_USER, krbpasswordexpiration="20991231000000Z")
    return _config(SYNC_USER, password)


@pytest.fixture(scope="session")
def sync_config():
    """The txwtf-sync account, set up as the runbook says, with a fresh
    password for this run. Synchronous so one setup serves every test's
    event loop; the clients themselves are made per test."""
    import asyncio

    return asyncio.run(_provision_sync_account())


@pytest.fixture
async def ipa(sync_config):
    async with FreeIPAClient(sync_config) as client:
        yield client


@pytest.fixture
async def admin():
    async with FreeIPAClient(admin_config()) as client:
        yield client


async def test_signs_in_and_reports_the_server(ipa):
    assert "IPA server version" in await ipa.ping()
    version = await ipa.server_api_version()
    assert tuple(map(int, version.split("."))) >= tuple(
        map(int, API_VERSION.split("."))
    )
    assert (await ipa.whoami())["arguments"] == [SYNC_USER]
    health = await ipa.health_check()
    assert health["ok"] and health["principal"] == SYNC_USER
    assert (await ipa.get_config())["ipamaxusernamelength"]


async def test_wrong_password_is_refused():
    async with FreeIPAClient(_config(SYNC_USER, "not-the-password")) as client:
        with pytest.raises(FreeIPAAuthError) as info:
            await client.ping()
    assert info.value.reason == "invalid-password"


async def test_a_stale_session_signs_in_again(ipa):
    await ipa.ping()
    ipa._cookie = "MagBearerToken=stale"
    assert await ipa.ping()


async def test_users(ipa, admin):
    uid = f"it-user-{RUN}"
    try:
        user = await ipa.add_user(
            uid,
            first="Ada",
            last="Lovelace",
            cn="Ada Lovelace",
            ssh_public_keys=[KEY],
            userclass=["txwtf-managed"],
        )
        assert user.uid == uid and user.uidnumber
        with pytest.raises(FreeIPADuplicate):
            await ipa.add_user(uid, first="A", last="L")
        full = await ipa.get_user(uid, all=True)
        assert full.ssh_public_keys == [KEY] and full.userclass == ["txwtf-managed"]
        assert full.cn == "Ada Lovelace" and not full.disabled

        assert await ipa.modify_user(uid, cn="Ada King") is True
        assert await ipa.modify_user(uid, cn="Ada King") is False
        assert await ipa.set_user_ssh_keys(uid, []) is True
        assert (await ipa.get_user(uid, all=True)).ssh_public_keys == []

        assert await ipa.disable_user(uid) is True
        assert await ipa.disable_user(uid) is False
        assert (await ipa.get_user(uid)).disabled is True
        assert await ipa.enable_user(uid) is True
        assert await ipa.enable_user(uid) is False
        found = await ipa.find_users(uid=uid, all=True)
        assert [u.uid for u in found] == [uid]
    finally:
        await admin.delete_user(uid, preserve=False)
    assert await ipa.get_user(uid) is None


async def test_a_name_a_group_holds_is_a_duplicate(ipa):
    with pytest.raises(FreeIPADuplicate) as info:
        await ipa.add_user("editors", first="A", last="L")
    assert info.value.code == 4024


async def test_the_service_account_cannot_touch_admins(ipa):
    with pytest.raises(FreeIPAAccessDenied):
        await ipa.modify_user("admin", givenname="Mallory")
    with pytest.raises(FreeIPAError):
        await ipa.disable_user("admin")
    with pytest.raises(FreeIPAMemberError):
        await ipa.add_group_members("admins", users=[SYNC_USER])


async def test_groups(ipa, admin):
    uid, name = f"it-member-{RUN}", f"txwtf-it-{RUN}"
    try:
        await ipa.add_user(uid, first="M", last="M")
        group, created = await ipa.ensure_group(name, description="it")
        assert created and group.gidnumber
        assert (await ipa.ensure_group(name))[1] is False
        res = await ipa.add_group_members(name, users=[uid])
        assert res.completed == 1
        res = await ipa.add_group_members(name, users=[uid])
        assert res.completed == 0 and res.errors() == []
        res = await ipa.add_group_members(name, users=[f"nosuch-{RUN}"], strict=False)
        # "no such entry" as admin, "no matching entry found" as txwtf-sync.
        assert res.errors() and res.errors()[0][2] == f"nosuch-{RUN}"
        assert (await ipa.get_group(name)).users == [uid]
        await ipa.remove_group_members(name, users=[uid])
        assert (await ipa.get_group(name)).users == []
    finally:
        await ipa.delete_group(name)
        await admin.delete_user(uid, preserve=False)


async def test_hosts_rules_and_batch(ipa, admin):
    uid = f"it-op-{RUN}"
    fqdn = f"m-{RUN}.hosts.{SERVER.split('.', 1)[1]}"
    hostgroup, rule = f"txwtf-it-machines-{RUN}", f"txwtf-it-m-{RUN}"
    try:
        await ipa.add_user(uid, first="O", last="P")
        host, otp = await ipa.add_host(
            fqdn, description=f"it {RUN}", userclass=["txwtf-managed"]
        )
        assert otp and host.has_password and not host.has_keytab
        assert await ipa.reset_host_otp(fqdn) not in ("", otp)
        assert await ipa.reset_host_otp(fqdn, otp="Chosen-OTP-1") == "Chosen-OTP-1"
        assert await ipa.disable_host(fqdn) is False  # never enrolled

        await ipa.ensure_hostgroup(hostgroup, description="it")
        await ipa.add_hostgroup_members(hostgroup, hosts=[fqdn])
        assert hostgroup in (await ipa.get_host(fqdn)).hostgroups

        await ipa.add_hbacrule(rule, description="it")
        res = await ipa.add_hbacrule_members(
            rule,
            users=[uid],
            hosts=[fqdn],
            services=["sshd", "login", "sudo", "sudo-i"],
        )
        assert res.completed == 6
        assert (await ipa.add_hbacrule_members(rule, users=[uid])).errors() == []
        hbac = await ipa.get_hbacrule(rule)
        assert hbac.users == [uid] and hbac.hosts == [fqdn]
        assert set(hbac.services) == {"sshd", "login", "sudo", "sudo-i"}
        assert await ipa.enable_hbacrule(rule) is True
        assert rule in [r.cn for r in await ipa.find_hbacrules(rule)]

        await ipa.add_sudorule(
            rule, cmdcategory="all", runasusercategory="all", runasgroupcategory="all"
        )
        await ipa.add_sudorule_members(rule, users=[uid], hosts=[fqdn])
        assert await ipa.add_sudorule_option(rule, "!authenticate") is True
        assert await ipa.add_sudorule_option(rule, "!authenticate") is False
        sudo = await ipa.get_sudorule(rule)
        assert sudo.users == [uid] and sudo.options == ["!authenticate"]
        assert sudo.cmdcategory == "all"

        out = await ipa.batch(
            [("host_show", [fqdn], {}), ("host_show", [f"nosuch-{RUN}.example"], {})]
        )
        assert out[0]["result"]["fqdn"] == [fqdn]
        assert isinstance(out[1], FreeIPANotFound)

        allow_all = await ipa.get_hbacrule("allow_all")
        assert allow_all is not None and allow_all.usercategory == "all"
    finally:
        await ipa.delete_sudorule(rule)
        await ipa.delete_hbacrule(rule)
        await ipa.call("hostgroup_del", hostgroup)
        await ipa.delete_host(fqdn)
        await admin.delete_user(uid, preserve=False)
    assert await ipa.get_host(fqdn) is None


# ---------------------------------------------------------------------------
# The sync (txwtf.core.freeipa_sync), end to end, as txwtf-sync
# ---------------------------------------------------------------------------


async def test_sync_end_to_end(sync_config, admin):
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from sqlmodel import select

    from txwtf.core import freeipa_sync as sync
    from txwtf.core.db import (
        SYSTEM_USER_ID,
        ensure_system_user,
        get_engine,
        get_session,
        init_db,
    )
    from txwtf.core.model import Group, GroupAssociation, User, UserSSHKey

    prefix = f"it{RUN}-"
    domain = SERVER.split(".", 1)[1]
    ada, bob, staff = f"ada{RUN}", f"bob{RUN}", f"staff{RUN}"
    pub = ed25519.Ed25519PrivateKey.generate().public_key()
    key = pub.public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()

    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    await ensure_system_user(engine)
    sync.set_transport(None)
    machine_id = None
    try:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as s:
            await sync.set_sync_settings(
                s,
                {
                    "enabled": True,
                    "server": sync_config.server,
                    "address": sync_config.address,
                    "username": sync_config.username,
                    "password": sync_config.password,
                    "ca_file": sync_config.ca_file,
                    "host_domain": f"hosts.{domain}",
                    "name_prefix": prefix,
                },
            )
            ids = {}
            for name in (ada, bob):
                user = User(
                    username=name,
                    email=f"{name}@example.test",
                    password="x",
                    name=f"{name.title()} Tester",
                    email_verified=True,
                )
                s.add(user)
                await s.commit()
                await s.refresh(user)
                ids[name] = user.id
            s.add(
                UserSSHKey(
                    user_id=ids[ada],
                    key_type=key.split()[0],
                    key_data=key.split()[1],
                    fingerprint="fp",
                )
            )
            group = Group(name=f"ops{RUN}", desc="ops")
            s.add(group)
            await s.commit()
            await s.refresh(group)
            s.add(GroupAssociation(group_id=group.id, user_id=ids[ada]))
            await s.commit()
            gid = group.id

        _, report = await sync.map_group(engine, gid, by_user_id=ids[ada])
        assert report.ran and report.errors == [] and report.users_created == 1
        user = await admin.get_user(ada, all=True)
        assert user.userclass == [f"{prefix}managed"] and user.ssh_public_keys == [key]
        assert {f"{prefix}users", f"{prefix}ops{RUN}"} <= set(user.groups)

        result = await sync.register_machine(engine, ids[ada], f"m{RUN}")
        machine_id = result["machine"].id
        fqdn = result["machine"].fqdn
        assert result["otp"] and result["sync"]["errors"] == []
        host = await admin.get_host(fqdn)
        assert host.has_password and f"{prefix}machines" in host.hostgroups
        rule = f"{prefix}m{machine_id}"
        hbac, sudo = await admin.get_hbacrule(rule), await admin.get_sudorule(rule)
        assert hbac.users == [ada] and hbac.hosts == [fqdn]
        assert set(hbac.services) == {"sshd", "login", "sudo", "sudo-i"}
        assert sudo.users == [ada] and sudo.options == ["!authenticate"]

        _, report = await sync.add_grant(
            engine, machine_id, user_id=ids[bob], sudo=True, by_user_id=ids[ada]
        )
        assert report.errors == []
        assert set((await admin.get_sudorule(rule)).users) == {ada, bob}

        # Idempotent against the real server too.
        report = await sync.reconcile(engine)
        assert report.ran and report.errors == [] and report.conflicts == 0
        assert (report.users_created, report.users_updated) == (0, 0)
        assert report.machines_changed == 0 and report.groups_changed == 0

        # An IPA admin's own user, added to txwtf's group and rule, stays:
        # txwtf removes only what it manages.
        await admin.add_user(staff, first="Staff", last="One")
        await admin.add_group_members(f"{prefix}ops{RUN}", users=[staff])
        await admin.add_hbacrule_members(rule, users=[staff])
        await sync.reconcile(engine)
        assert staff in (await admin.get_group(f"{prefix}ops{RUN}")).users
        assert staff in (await admin.get_hbacrule(rule)).users
        await admin.remove_hbacrule_members(rule, users=[staff])

        async with get_session(engine, user_id=SYSTEM_USER_ID) as s:
            row = await s.get(User, ids[bob])
            row.enabled = False
            s.add(row)
            await s.commit()
        await sync.reconcile(engine, user_ids=[ids[bob]])
        assert (await admin.get_user(bob)).disabled
        assert (await admin.get_sudorule(rule)).users == [ada]

        await sync.delete_machine(engine, machine_id)
        machine_id = None
        assert await admin.get_host(fqdn) is None
        assert await admin.get_hbacrule(rule) is None
        assert await admin.get_sudorule(rule) is None
        # No machine left, but still in a mapped group: still enabled.
        assert not (await admin.get_user(ada)).disabled
    finally:
        if machine_id is not None:
            await sync.delete_machine(engine, machine_id)
        for uid in (ada, bob, staff):
            await admin.delete_user(uid, preserve=False)
        for group_name in (f"{prefix}ops{RUN}", f"{prefix}users"):
            await admin.delete_group(group_name)
        try:
            await admin.call("hostgroup_del", f"{prefix}machines")
        except FreeIPANotFound:
            pass
        await engine.dispose()


async def test_sync_sees_an_existing_account_as_a_conflict(sync_config, admin):
    """D4 on a real server: txwtf-sync can see an account an IPA admin made,
    leaves it alone as a conflict, and manages it only once linked."""
    from txwtf.core import freeipa_sync as sync
    from txwtf.core.db import (
        SYSTEM_USER_ID,
        ensure_system_user,
        get_engine,
        get_session,
        init_db,
    )
    from txwtf.core.model import FreeIPAAccount, Group, GroupAssociation, User
    from sqlmodel import select

    prefix = f"ic{RUN}-"
    name = f"carl{RUN}"
    await admin.add_user(name, first="Carl", last="Native")
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    await ensure_system_user(engine)
    sync.set_transport(None)
    try:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as s:
            await sync.set_sync_settings(
                s,
                {
                    "enabled": True,
                    "server": sync_config.server,
                    "address": sync_config.address,
                    "username": sync_config.username,
                    "password": sync_config.password,
                    "ca_file": sync_config.ca_file,
                    "name_prefix": prefix,
                },
            )
            user = User(
                username=name,
                email=f"{name}@example.test",
                password="x",
                name="Carl Txwtf",
                email_verified=True,
            )
            group = Group(name=f"ops{RUN}", desc="ops")
            s.add(user)
            s.add(group)
            await s.commit()
            await s.refresh(user)
            await s.refresh(group)
            s.add(GroupAssociation(group_id=group.id, user_id=user.id))
            await s.commit()
            user_id, gid = user.id, group.id

        _, report = await sync.map_group(engine, gid, by_user_id=user_id)
        assert report.conflicts == 1
        async with get_session(engine, user_id=SYSTEM_USER_ID) as s:
            account = (
                await s.exec(
                    select(FreeIPAAccount).where(FreeIPAAccount.user_id == user_id)
                )
            ).first()
        assert account.state == "conflict" and "did not create" in account.reason
        native = await admin.get_user(name, all=True)
        assert native.sn == "Native" and native.userclass == []
        assert name not in (await admin.get_group(f"{prefix}ops{RUN}")).users

        account, _ = await sync.link_account(engine, user_id, name)
        assert account.state == "active"
        linked = await admin.get_user(name, all=True)
        assert linked.sn == "Txwtf"
        assert name in (await admin.get_group(f"{prefix}ops{RUN}")).users
    finally:
        await admin.delete_user(name, preserve=False)
        for group_name in (f"{prefix}ops{RUN}", f"{prefix}users"):
            await admin.delete_group(group_name)
        await engine.dispose()
