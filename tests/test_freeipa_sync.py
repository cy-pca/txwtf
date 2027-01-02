"""
txwtf.core.freeipa_sync against tests.freeipa_fake.FakeFreeIPA.

What FreeIPA should hold, from txwtf's tables (FREEIPA_INTEGRATION.md D1-D7):
who is pushed and who isn't, uids and conflicts, disable-never-delete, mapped
groups, machines with their host group, HBAC and sudo rules, grants, the
enrollment password, the sweep, an unreachable server, and the change hooks.
Every run is checked to be idempotent: a second run changes nothing.
"""

import asyncio

import httpx
import pytest
from sqlmodel import select

from tests.freeipa_fake import FakeFreeIPA
from txwtf.core import freeipa_sync as sync
from txwtf.core.db import (
    SYSTEM_USER_ID,
    ensure_system_user,
    get_engine,
    get_session,
    init_db,
)
from txwtf.core.freeipa_sync import FreeIPASyncError, shadow_uid, uid_problem
from txwtf.core.model import (
    FederatedIdentity,
    FreeIPAAccount,
    FreeIPAGroupMap,
    Group,
    GroupAssociation,
    Machine,
    User,
    UserSSHKey,
)

KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
    " ada@laptop"
)


@pytest.fixture
def fake():
    server = FakeFreeIPA()
    sync.set_transport(server.transport())
    yield server
    sync.set_transport(None)


@pytest.fixture
async def engine():
    eng = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(eng)
    await ensure_system_user(eng)
    yield eng
    await eng.dispose()


async def _configure(engine, **extra):
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        await sync.set_sync_settings(
            session,
            {
                "enabled": True,
                "server": "ipa.example.test",
                "password": "fake-service-password",
                "host_domain": "hosts.example.test",
                **extra,
            },
        )


async def _user(engine, username, **kw) -> int:
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        user = User(
            username=username,
            email=kw.pop("email", f"{username}@example.test"),
            password="x",
            name=kw.pop("name", f"{username.title()} Tester"),
            email_verified=kw.pop("email_verified", True),
            **kw,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


async def _group(engine, name, *members) -> int:
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        group = Group(name=name, desc=name)
        session.add(group)
        await session.commit()
        await session.refresh(group)
        for uid in members:
            session.add(GroupAssociation(group_id=group.id, user_id=uid))
        await session.commit()
        return group.id


async def _account(engine, user_id) -> FreeIPAAccount:
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        return (
            await session.exec(
                select(FreeIPAAccount).where(FreeIPAAccount.user_id == user_id)
            )
        ).first()


async def _set_user(engine, user_id, **fields):
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        user = await session.get(User, user_id)
        for k, v in fields.items():
            setattr(user, k, v)
        session.add(user)
        await session.commit()


def _mutations(fake, since=0):
    reads = ("_show", "_find", "ping", "whoami", "env", "config_show")
    return [
        m for m in fake.methods()[since:] if not m.endswith(reads) and m not in reads
    ]


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------


def test_uid_rules():
    assert uid_problem("ada", 32) is None
    assert uid_problem("a" * 33, 32)
    assert "reserved" in uid_problem("root", 32)
    assert "reserved" in uid_problem("systemd-network", 32)
    assert "reserved" in uid_problem("_apt", 32)
    assert uid_problem("ipanema", 32) is None
    assert uid_problem("bad uid", 32)


def test_shadow_uids_are_namespaced_and_never_collide():
    assert shadow_uid("bob", "peer.example", "sub-1") == "bob.peer.example"
    long = shadow_uid("bob", "a-very-long-domain-name.example.org", "sub-1")
    assert long.startswith("bob.") and long.count(".") == 1 and len(long) == 12
    odd = shadow_uid("Bob Smith!", "peer.example", "sub-2")
    assert odd.count(".") == 1 and odd.startswith("bobsmith.")
    # Same name, different identity: different uid.
    assert shadow_uid("x" * 40, "p.example", "a") != shadow_uid(
        "x" * 40, "p.example", "b"
    )
    assert shadow_uid("", "peer.example", "s").startswith("user.")


def test_name_parts():
    user = User(username="ada", name="Ada  King Lovelace")
    assert sync.name_parts(user) == ("Ada", "King Lovelace", "Ada King Lovelace")
    assert sync.name_parts(User(username="ada", name="Ada")) == ("Ada", "Ada", "Ada")
    assert sync.name_parts(User(username="ada", name=" ")) == ("ada", "ada", "ada")


def test_every_freeipa_setting_is_known():
    """A setting another process wrote (``txwtf freeipa bootstrap``, say) is
    read through from the table only when the schema knows it; an unknown one
    stays invisible to a running instance until its tree reconciles."""
    from txwtf.core import settings_schema
    from txwtf.core.freeipa import _ADMIN_FIELDS

    for key in list(_ADMIN_FIELDS) + list(sync._SYNC_FIELDS):
        assert settings_schema.is_known(f"freeipa.{key}"), key


async def test_settings(engine):
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        settings = await sync.get_sync_settings(session)
        assert not settings.active and settings.name_prefix == "txwtf-"
        settings = await sync.set_sync_settings(
            session,
            {
                "enabled": True,
                "server": "ipa.example.test",
                "password": "pw",
                "host_domain": "Hosts.Example.Test",
                "name_prefix": "dev-",
                "sync_federated": True,
                "max_uid_length": 64,
            },
        )
        assert settings.active and settings.host_domain == "hosts.example.test"
        assert settings.user_group == "dev-users" and settings.rule_name(3) == "dev-m3"
        assert "password" not in settings.public()
        for bad in (
            {"name_prefix": ""},
            {"name_prefix": "Bad Prefix"},
            {"host_domain": "nodots"},
            {"max_uid_length": 4},
            {"sync_federated": "yes"},
            {"nosuch": 1},
            {"server": "x"},
        ):
            with pytest.raises(ValueError):
                await sync.set_sync_settings(session, bad)


# ---------------------------------------------------------------------------
# Reconcile: users and groups
# ---------------------------------------------------------------------------


async def test_off_or_unconfigured_does_nothing(engine, fake):
    report = await sync.reconcile(engine)
    assert not report.ran and report.reason == "freeipa_disabled"
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        await sync.set_sync_settings(session, {"enabled": True})
    report = await sync.reconcile(engine)
    assert report.reason == "freeipa_not_configured"
    assert fake.calls == []
    with pytest.raises(FreeIPASyncError) as info:
        await sync.register_machine(engine, 1, "m1")
    assert info.value.status == 503


async def test_pushes_mapped_groups_members_and_only_them(engine, fake):
    await _configure(engine)
    ada = await _user(engine, "ada", name="Ada Lovelace")
    bob = await _user(engine, "Bob", email_verified=False)
    guest = await _user(engine, "guest-abc", is_guest=True)
    shadow = await _user(engine, "carl@peer.example", home_domain="peer.example")
    loner = await _user(engine, "loner")
    gid = await _group(engine, "ops", ada, bob, guest, shadow)
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        session.add(
            UserSSHKey(
                user_id=ada,
                key_type="ssh-ed25519",
                key_data=KEY.split()[1],
                comment="ada@laptop",
                fingerprint="fp",
            )
        )
        await session.commit()
    await sync.map_group(engine, gid, by_user_id=ada)

    assert set(fake.users) == {"ada", "bob"}
    a = fake.users["ada"]
    assert (
        a["givenname"] == ["Ada"]
        and a["sn"] == ["Lovelace"]
        and a["cn"] == ["Ada Lovelace"]
    )
    assert a["mail"] == ["ada@example.test"]
    assert a["ipasshpubkey"] == [KEY]
    assert a["userclass"] == ["txwtf-managed"]
    assert "mail" not in fake.users["bob"]  # not verified
    assert set(fake.groups["txwtf-users"]["member_user"]) == {"ada", "bob"}
    assert set(fake.groups["txwtf-ops"]["member_user"]) == {"ada", "bob"}
    assert (await _account(engine, ada)).state == "active"
    assert await _account(engine, guest) is None
    assert await _account(engine, shadow) is None
    assert await _account(engine, loner) is None

    # Idempotent: the next full run reads, and writes nothing.
    before = len(fake.calls)
    report = await sync.reconcile(engine)
    assert report.ran and report.errors == [] and report.users_created == 0
    assert _mutations(fake, before) == []


async def test_changes_flow_and_users_are_disabled_never_deleted(engine, fake):
    await _configure(engine)
    ada = await _user(engine, "ada")
    bob = await _user(engine, "bob")
    gid = await _group(engine, "ops", ada, bob)
    await sync.map_group(engine, gid, by_user_id=ada)

    await _set_user(engine, ada, name="Ada King")
    await _set_user(engine, bob, enabled=False)
    report = await sync.reconcile(engine)
    assert report.users_updated == 1 and report.users_disabled == 1
    assert fake.users["ada"]["cn"] == ["Ada King"]
    assert fake.users["bob"]["nsaccountlock"] is True
    assert "bob" not in fake.groups["txwtf-ops"].get("member_user", [])
    assert (await _account(engine, bob)).state == "disabled"

    await _set_user(engine, bob, enabled=True)
    report = await sync.reconcile(engine, user_ids=[bob])
    assert report.users_enabled == 1 and fake.users["bob"]["nsaccountlock"] is False
    assert "bob" in fake.groups["txwtf-ops"]["member_user"]

    # Leaving every mapped group: disabled, still there.
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        ga = (
            await session.exec(
                select(GroupAssociation).where(GroupAssociation.user_id == bob)
            )
        ).first()
        await session.delete(ga)
        await session.commit()
    await sync.reconcile(engine)
    assert fake.users["bob"]["nsaccountlock"] is True
    assert "bob" in fake.users and fake.preserved == {}
    assert "user_del" not in fake.methods()


async def test_conflicts_and_their_resolution(engine, fake):
    await _configure(engine)
    fake.users["carol"] = {
        "uid": ["carol"],
        "givenname": ["C"],
        "sn": ["IPA"],
        "cn": ["C IPA"],
        "nsaccountlock": False,
    }
    carol = await _user(engine, "carol")
    joe = await _user(engine, "joe")
    big_joe = await _user(engine, "Joe")
    root = await _user(engine, "root")
    gid = await _group(engine, "ops", carol, joe, big_joe, root)
    await sync.map_group(engine, gid, by_user_id=joe)

    c = await _account(engine, carol)
    assert c.state == "conflict" and "did not create" in c.reason
    assert fake.users["carol"]["sn"] == ["IPA"]  # untouched
    j = await _account(engine, big_joe)
    assert j.state == "conflict" and "already belongs" in j.reason
    r = await _account(engine, root)
    assert r.state == "conflict" and "reserved" in r.reason
    assert (await _account(engine, joe)).state == "active"

    # An admin adopts carol's IPA account, and pushes root and Joe elsewhere.
    await sync.link_account(engine, carol, "carol")
    assert (await _account(engine, carol)).state == "active"
    assert fake.users["carol"]["sn"] == ["Tester"]
    await sync.set_uid_override(engine, root, "root-user")
    await sync.set_uid_override(engine, big_joe, "joe2")
    assert (
        await _account(engine, root)
    ).state == "active" and "root-user" in fake.users
    assert "joe2" in fake.users
    with pytest.raises(FreeIPASyncError) as info:
        await sync.set_uid_override(engine, root, "other")
    assert info.value.status == 409
    with pytest.raises(FreeIPASyncError):
        await sync.set_uid_override(engine, root, "joe")
    with pytest.raises(FreeIPASyncError) as info:
        await sync.link_account(engine, root, "nobody-here")
    assert info.value.status == 404


async def test_a_group_holding_the_name_is_a_conflict(engine, fake):
    await _configure(engine)
    fake.groups["devs"] = {"cn": ["devs"], "gidnumber": ["1000009"]}
    devs = await _user(engine, "devs")
    gid = await _group(engine, "ops", devs)
    await sync.map_group(engine, gid, by_user_id=devs)
    account = await _account(engine, devs)
    assert account.state == "conflict" and "private group" in account.reason


async def test_federated_users_when_on(engine, fake):
    await _configure(engine, sync_federated=True)
    shadow = await _user(engine, "carl@peer.example", home_domain="peer.example")
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        session.add(
            FederatedIdentity(
                origin_domain="peer.example",
                remote_subject="sub-carl",
                user_id=shadow,
                remote_username="carl",
                remote_email="carl@peer.example",
            )
        )
        await session.commit()
    gid = await _group(engine, "ops", shadow)
    await sync.map_group(engine, gid, by_user_id=shadow)
    assert "carl.peer.example" in fake.users


async def test_one_users_failure_does_not_stop_the_rest(engine, fake):
    await _configure(engine)
    ada = await _user(engine, "ada")
    bob = await _user(engine, "bob")
    gid = await _group(engine, "ops", ada, bob)
    orig = fake._user_add

    def flaky(args, opts):
        if args[0] == "ada":
            from tests.freeipa_fake import _Err

            raise _Err(3009, "ValidationError", "invalid 'first': nope")
        return orig(args, opts)

    fake._user_add = flaky
    await sync.map_group(engine, gid, by_user_id=bob)
    a = await _account(engine, ada)
    assert a.state == "error" and "invalid" in a.reason
    assert (await _account(engine, bob)).state == "active"


async def test_unreachable_or_refused_stops_the_run(engine, fake):
    await _configure(engine, max_retries=0)
    ada = await _user(engine, "ada")
    gid = await _group(engine, "ops", ada)
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        session.add(FreeIPAGroupMap(group_id=gid, ipa_name="txwtf-ops"))
        await session.commit()
    fake.fail_next = [httpx.ConnectError("down")]
    report = await sync.reconcile(engine)
    assert not report.ran and "unreachable" in report.reason

    await _configure(engine, password="wrong")
    report = await sync.reconcile(engine)
    assert not report.ran and "refused" in report.reason


async def test_unmapping_deletes_the_ipa_group(engine, fake):
    await _configure(engine)
    ada = await _user(engine, "ada")
    gid = await _group(engine, "ops", ada)
    mapping, _ = await sync.map_group(engine, gid, by_user_id=ada)
    assert mapping.ipa_name == "txwtf-ops" and "txwtf-ops" in fake.groups
    with pytest.raises(FreeIPASyncError):
        await sync.map_group(engine, gid, ipa_name="txwtf-other", by_user_id=ada)
    with pytest.raises(FreeIPASyncError):
        await sync.map_group(engine, gid, ipa_name="admins", by_user_id=ada)
    await sync.unmap_group(engine, gid)
    assert "txwtf-ops" not in fake.groups
    assert fake.users["ada"]["nsaccountlock"] is True
    with pytest.raises(FreeIPASyncError) as info:
        await sync.unmap_group(engine, gid)
    assert info.value.status == 404


# ---------------------------------------------------------------------------
# Machines and grants
# ---------------------------------------------------------------------------


async def test_machine_lifecycle(engine, fake):
    await _configure(engine)
    ada = await _user(engine, "ada")
    bob = await _user(engine, "bob")
    cat = await _user(engine, "cat")
    team = await _group(engine, "team", cat)

    with pytest.raises(FreeIPASyncError):
        await sync.register_machine(engine, ada, "-bad-")
    result = await sync.register_machine(engine, ada, "Build1", "the build box")
    machine = result["machine"]
    fqdn = "build1.hosts.example.test"
    assert machine.fqdn == fqdn and result["otp"]
    assert f"--hostname={fqdn}" in result["install_command"]
    assert "--server=ipa.example.test" in result["install_command"]
    assert "--domain=example.test" in result["install_command"]
    assert any("allow_all" in w for w in result["warnings"])
    assert fake.hosts[fqdn]["_otp"] == result["otp"]
    assert fqdn in fake.hostgroups["txwtf-machines"]["member_host"]
    rule = f"txwtf-m{machine.id}"
    hbac, sudo = fake.hbacrules[rule], fake.sudorules[rule]
    assert hbac["memberuser_user"] == ["ada"] and hbac["memberhost_host"] == [fqdn]
    assert set(hbac["memberservice_hbacsvc"]) == {"sshd", "login", "sudo", "sudo-i"}
    assert sudo["memberuser_user"] == ["ada"] and sudo["ipasudoopt"] == [
        "!authenticate"
    ]
    assert sudo["cmdcategory"] == ["all"]
    with pytest.raises(FreeIPASyncError) as info:
        await sync.register_machine(engine, bob, "build1")
    assert info.value.status == 409

    # A user grant, then sudo for it, then a group grant.
    g_bob, _ = await sync.add_grant(engine, machine.id, user_id=bob, by_user_id=ada)
    assert set(hbac["memberuser_user"]) == {"ada", "bob"}
    assert sudo["memberuser_user"] == ["ada"]
    await sync.add_grant(engine, machine.id, user_id=bob, sudo=True, by_user_id=ada)
    assert set(sudo["memberuser_user"]) == {"ada", "bob"}
    g_team, _ = await sync.add_grant(engine, machine.id, group_id=team, by_user_id=ada)
    assert fake.groups["txwtf-team"]["member_user"] == ["cat"]
    assert hbac["memberuser_group"] == ["txwtf-team"]
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        mapping = (await session.exec(select(FreeIPAGroupMap))).first()
    assert mapping.implicit
    with pytest.raises(FreeIPASyncError):
        await sync.add_grant(engine, machine.id, user_id=ada, by_user_id=ada)
    with pytest.raises(FreeIPASyncError):
        await sync.add_grant(engine, machine.id, by_user_id=ada)

    before = len(fake.calls)
    await sync.reconcile(engine)
    assert _mutations(fake, before) == []

    # Revoking the group grant drops its implicit mapping and IPA group.
    await sync.remove_grant(engine, machine.id, g_team.id)
    assert "txwtf-team" not in fake.groups
    assert hbac.get("memberuser_group", []) == []
    assert fake.users["cat"]["nsaccountlock"] is True
    await sync.remove_grant(engine, machine.id, g_bob.id)
    assert hbac["memberuser_user"] == ["ada"] and sudo["memberuser_user"] == ["ada"]
    with pytest.raises(FreeIPASyncError) as info:
        await sync.remove_grant(engine, machine.id, g_bob.id)
    assert info.value.status == 404

    # Enrollment: the host gets a keytab; only an admin may reset it then.
    new = await sync.reset_machine_otp(engine, machine.id, admin=False)
    assert new["otp"] != result["otp"]
    fake.enroll(fqdn)
    await sync.reconcile(engine, machine_ids=[machine.id])
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        row = await session.get(Machine, machine.id)
    assert row.state == "enrolled" and row.enrolled_at is not None
    with pytest.raises(FreeIPASyncError) as info:
        await sync.reset_machine_otp(engine, machine.id, admin=False)
    assert info.value.status == 409
    again = await sync.reset_machine_otp(engine, machine.id, admin=True)
    assert again["otp"] and not fake.hosts[fqdn]["has_keytab"]

    # Removal takes the host and both rules, and disables the owner.
    await sync.delete_machine(engine, machine.id)
    assert fqdn not in fake.hosts
    assert rule not in fake.hbacrules and rule not in fake.sudorules
    assert fake.users["ada"]["nsaccountlock"] is True
    with pytest.raises(FreeIPASyncError):
        await sync.delete_machine(engine, machine.id)


async def test_a_missing_host_is_an_error_until_its_password_is_reset(engine, fake):
    await _configure(engine)
    ada = await _user(engine, "ada")
    machine = (await sync.register_machine(engine, ada, "m1"))["machine"]
    del fake.hosts[machine.fqdn]
    await sync.reconcile(engine)
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        assert (await session.get(Machine, machine.id)).state == "error"
    result = await sync.reset_machine_otp(engine, machine.id, admin=False)
    assert result["otp"] and machine.fqdn in fake.hosts


async def test_the_full_run_sweeps_rules_of_machines_gone(engine, fake):
    await _configure(engine)
    ada = await _user(engine, "ada")
    gid = await _group(engine, "ops", ada)
    await sync.map_group(engine, gid, by_user_id=ada)
    mine = {
        "cn": ["txwtf-m999"],
        "ipaenabledflag": [True],
        "description": ["txwtf machine 999 (gone.example)"],
    }
    fake.hbacrules["txwtf-m999"] = dict(mine)
    fake.sudorules["txwtf-m999"] = dict(mine)
    # Named like txwtf's, but not described as txwtf's: not ours to delete.
    fake.hbacrules["txwtf-m998"] = {
        "cn": ["txwtf-m998"],
        "ipaenabledflag": [True],
        "description": ["ops' own"],
    }
    fake.hbacrules["txwtf-mine"] = {"cn": ["txwtf-mine"], "ipaenabledflag": [True]}
    report = await sync.reconcile(engine)
    assert report.rules_removed == 2
    assert "txwtf-m999" not in fake.hbacrules and "txwtf-m999" not in fake.sudorules
    assert "txwtf-m998" in fake.hbacrules and "txwtf-mine" in fake.hbacrules
    assert any("allow_all" in w for w in report.warnings)
    fake.hbacrules["allow_all"]["ipaenabledflag"] = [False]
    assert (await sync.reconcile(engine)).warnings == []


async def test_what_others_add_stays_and_what_txwtf_manages_is_put_back(engine, fake):
    await _configure(engine)
    ada = await _user(engine, "ada")
    bob = await _user(engine, "bob")
    gid = await _group(engine, "ops", ada)
    other = await _group(engine, "others", bob)
    await sync.map_group(engine, gid, by_user_id=ada)
    await sync.map_group(engine, other, by_user_id=ada)
    machine = (await sync.register_machine(engine, ada, "m1"))["machine"]
    rule = f"txwtf-m{machine.id}"
    # An IPA admin's own user and group, added by hand to txwtf's objects.
    fake.users["staff1"] = {"uid": ["staff1"], "givenname": ["S"], "sn": ["One"]}
    fake.groups["noc"] = {"cn": ["noc"], "gidnumber": ["1000020"]}
    fake.groups["txwtf-ops"]["member_user"].append("staff1")
    fake.hbacrules[rule]["memberuser_user"] += ["staff1", "bob"]
    fake.hbacrules[rule].setdefault("memberuser_group", []).append("noc")
    fake.hbacrules[rule]["memberservice_hbacsvc"].append("crond")
    fake.sudorules[rule]["memberuser_user"].remove("ada")
    fake.sudorules[rule]["ipasudoopt"] = []
    fake.groups["txwtf-ops"]["member_user"].append("bob")  # a txwtf user, wrongly

    await sync.reconcile(engine)
    hbac, sudo = fake.hbacrules[rule], fake.sudorules[rule]
    assert set(hbac["memberuser_user"]) == {"ada", "staff1"}  # bob out, staff1 stays
    assert hbac["memberuser_group"] == ["noc"]
    assert "crond" in hbac["memberservice_hbacsvc"]
    assert sudo["memberuser_user"] == ["ada"]
    assert sudo["ipasudoopt"] == ["!authenticate"]
    assert set(fake.groups["txwtf-ops"]["member_user"]) == {"ada", "staff1"}


async def test_an_existing_group_is_adopted_and_left_on_unmap(engine, fake):
    await _configure(engine)
    ada = await _user(engine, "ada")
    gid = await _group(engine, "legacy", ada)
    fake.users["staff1"] = {"uid": ["staff1"], "givenname": ["S"], "sn": ["One"]}
    fake.groups["txwtf-legacy"] = {
        "cn": ["txwtf-legacy"],
        "gidnumber": ["1000030"],
        "member_user": ["staff1"],
    }
    mapping, _ = await sync.map_group(
        engine, gid, ipa_name="txwtf-legacy", by_user_id=ada
    )
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        row = (await session.exec(select(FreeIPAGroupMap))).first()
    assert row.created_in_ipa is False
    assert set(fake.groups["txwtf-legacy"]["member_user"]) == {"staff1", "ada"}
    await sync.unmap_group(engine, gid)
    assert fake.groups["txwtf-legacy"]["member_user"] == ["staff1"]

    # One txwtf made is deleted on unmap.
    fresh = await _group(engine, "fresh", ada)
    made, _ = await sync.map_group(engine, fresh, by_user_id=ada)
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        row = (
            await session.exec(
                select(FreeIPAGroupMap).where(FreeIPAGroupMap.group_id == fresh)
            )
        ).first()
    assert row.created_in_ipa is True and made.ipa_name in fake.groups
    await sync.unmap_group(engine, fresh)
    assert made.ipa_name not in fake.groups


async def test_status(engine, fake):
    status = await sync.status(engine)
    assert status["server"] is None and status["settings"]["enabled"] is False
    await _configure(engine)
    ada = await _user(engine, "ada")
    gid = await _group(engine, "ops", ada)
    await sync.map_group(engine, gid, by_user_id=ada)
    status = await sync.status(engine)
    assert status["server"]["ok"] and status["allow_all_enabled"] is True
    assert status["accounts"] == {"active": 1}
    assert status["warnings"] and "password" not in status["settings"]


# ---------------------------------------------------------------------------
# SSH keys and change hooks
# ---------------------------------------------------------------------------


async def test_ssh_keys_and_the_change_hooks(engine, fake):
    await _configure(engine)
    ada = await _user(engine, "ada")
    gid = await _group(engine, "ops", ada)
    await sync.map_group(engine, gid, by_user_id=ada)
    queue = sync.install_change_hooks(engine, delay_seconds=0.01)
    try:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            key = await sync.add_ssh_key(session, ada, KEY)
            with pytest.raises(ValueError, match="already"):
                await sync.add_ssh_key(session, ada, KEY)
            with pytest.raises(ValueError):
                await sync.add_ssh_key(session, ada, "ssh-dss AAAA")
        await asyncio.sleep(0.05)
        await queue.drain()
        assert fake.users["ada"]["ipasshpubkey"] == [KEY]

        # A new member of a mapped group, through any path, is pushed.
        bob = await _user(engine, "bob")
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            session.add(GroupAssociation(group_id=gid, user_id=bob))
            await session.commit()
        await asyncio.sleep(0.05)
        await queue.drain()
        assert "bob" in fake.users and "bob" in fake.groups["txwtf-ops"]["member_user"]

        # Touching a user's activity is not a change; their name is.
        before = len(fake.calls)
        from datetime import datetime, timezone

        await _set_user(engine, ada, accessed_time=datetime.now(timezone.utc))
        await asyncio.sleep(0.05)
        await queue.drain()
        assert len(fake.calls) == before
        await _set_user(engine, ada, name="Ada Renamed")
        await asyncio.sleep(0.05)
        await queue.drain()
        assert fake.users["ada"]["cn"] == ["Ada Renamed"]

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            assert await sync.remove_ssh_key(session, ada, key.id) is True
            assert await sync.remove_ssh_key(session, ada, key.id) is False
        await asyncio.sleep(0.05)
        await queue.drain()
        assert fake.users["ada"].get("ipasshpubkey", []) == []
        assert queue.runs >= 4
    finally:
        await sync.remove_change_hooks()
    assert sync.get_change_queue() is None


async def test_too_many_keys(engine):
    from txwtf.core.ssh_keys import MAX_KEYS_PER_USER

    ada = await _user(engine, "ada")
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        for i in range(MAX_KEYS_PER_USER):
            session.add(
                UserSSHKey(
                    user_id=ada,
                    key_type="ssh-ed25519",
                    key_data=f"k{i}",
                    fingerprint=f"fp{i}",
                )
            )
        await session.commit()
        with pytest.raises(ValueError, match="At most"):
            await sync.add_ssh_key(session, ada, KEY)


def test_migration_fi1a(tmp_path):
    """fi1a on a database that predates it: creates the five tables, is
    guarded against a second run, and the downgrade drops them."""
    import sqlalchemy as sa

    from tests.test_e2ee_devices import _load_migration, _run

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'pre_fi1a.db'}")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE user (id INTEGER PRIMARY KEY)"))
        conn.execute(sa.text('CREATE TABLE "group" (id INTEGER PRIMARY KEY)'))
    m = _load_migration("fi1a_freeipa.py")
    assert m.down_revision == "bg1a"
    tables = {
        "freeipa_account",
        "freeipa_group_map",
        "user_ssh_key",
        "machine",
        "machine_grant",
    }
    _run(engine, m.upgrade)
    _run(engine, m.upgrade)
    assert tables <= set(sa.inspect(engine).get_table_names())
    cols = {c["name"] for c in sa.inspect(engine).get_columns("machine_grant")}
    assert {"machine_id", "user_id", "group_id", "sudo", "granted_by"} <= cols
    with engine.begin() as conn:
        conn.execute(sa.text("INSERT INTO user (id) VALUES (1)"))
        conn.execute(
            sa.text(
                "INSERT INTO machine (name, fqdn, owner_user_id, description, state)"
                " VALUES ('m1', 'm1.example', 1, '', 'registered')"
            )
        )
    _run(engine, m.downgrade)
    assert not tables & set(sa.inspect(engine).get_table_names())
    engine.dispose()
