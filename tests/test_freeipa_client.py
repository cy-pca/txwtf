"""
Tests for txwtf.core.freeipa: the FreeIPA JSON-RPC client.

Everything here runs against :class:`tests.freeipa_fake.FakeFreeIPA` through
``httpx.MockTransport``: no network, no container. The live server is
tests/test_freeipa_integration.py's.
"""

from __future__ import annotations

import json
import logging
import ssl

import httpx
import pytest

from tests.freeipa_fake import FakeFreeIPA
from txwtf.core import freeipa
from txwtf.core.db import SYSTEM_USER_ID, get_engine, get_session, init_db
from txwtf.core.freeipa import (
    API_VERSION,
    FreeIPAAccessDenied,
    FreeIPAAuthError,
    FreeIPAClient,
    FreeIPAConfig,
    FreeIPADuplicate,
    FreeIPAError,
    FreeIPAMemberError,
    FreeIPANoChange,
    FreeIPANotFound,
    FreeIPAUnavailable,
    FreeIPAValidationError,
    MemberResult,
    error_from_response,
    get_freeipa_config,
    set_freeipa_settings,
)

SECRET = "fake-service-password"


def _config(**kw) -> FreeIPAConfig:
    base = dict(
        enabled=True,
        server="ipa.example.test",
        username="txwtf-sync",
        password=SECRET,
    )
    base.update(kw)
    return FreeIPAConfig(**base)


class _Sleeps:
    def __init__(self):
        self.delays = []

    async def __call__(self, delay):
        self.delays.append(delay)


def _client(fake: FakeFreeIPA, sleeps=None, **kw) -> FreeIPAClient:
    return FreeIPAClient(
        _config(**kw), transport=fake.transport(), sleep=sleeps or _Sleeps()
    )


# ---------------------------------------------------------------------------
# Configuration and settings
# ---------------------------------------------------------------------------


def test_config_requires_server_and_credentials():
    with pytest.raises(ValueError):
        FreeIPAClient(FreeIPAConfig())
    with pytest.raises(ValueError):
        FreeIPAClient(FreeIPAConfig(server="ipa.example.test"))
    assert _config().configured


def test_config_never_shows_the_password():
    cfg = _config()
    assert SECRET not in repr(cfg)
    public = cfg.public()
    assert "password" not in public
    assert public["password_configured"] is True
    assert SECRET not in json.dumps(public)


def test_urls_use_the_address_but_name_the_server():
    cfg = _config(address="127.0.0.1:8443")
    assert cfg.base_url == "https://127.0.0.1:8443"
    assert cfg.referer == "https://ipa.example.test/ipa"
    assert _config().base_url == "https://ipa.example.test"


def test_ssl_context_verifies(tmp_path):
    ctx = freeipa.ssl_context(_config())
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    with pytest.raises((FileNotFoundError, ssl.SSLError, OSError)):
        freeipa.ssl_context(_config(ca_file=str(tmp_path / "missing.pem")))


@pytest.mark.asyncio
async def test_settings_default_off_and_round_trip():
    eng = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(eng)
    async with get_session(eng, user_id=SYSTEM_USER_ID) as session:
        cfg = await get_freeipa_config(session)
        assert cfg.enabled is False
        assert cfg.configured is False
        assert cfg.username == "txwtf-sync"
        assert cfg.timeout_seconds == 30

        cfg = await set_freeipa_settings(
            session,
            {
                "enabled": True,
                "server": "IPA1.ipa.Example.Test",
                "address": "10.0.0.5:443",
                "password": SECRET,
                "ca_file": "/etc/ipa/ca.crt",
                "max_concurrency": 2,
                "timeout_seconds": 10,
            },
        )
        assert cfg.enabled and cfg.configured
        assert cfg.server == "ipa1.ipa.example.test"
        assert cfg.address == "10.0.0.5:443"
        assert cfg.max_concurrency == 2

        # An empty password leaves the stored one alone.
        cfg = await set_freeipa_settings(session, {"password": "", "max_retries": 0})
        assert cfg.password == SECRET
        assert cfg.max_retries == 0

    async with get_session(eng, user_id=SYSTEM_USER_ID) as session:
        cfg = await get_freeipa_config(session)
        assert cfg.password == SECRET and cfg.timeout_seconds == 10


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"nosuch": 1},
        {"enabled": "yes"},
        {"server": "not a host"},
        {"server": "localhost"},
        {"address": "10.0.0.5:99999"},
        {"address": "[::1]:x"},
        {"address": "[nope]"},
        {"address": "a b"},
        {"timeout_seconds": 0},
        {"max_concurrency": True},
        {"username": 5},
    ],
)
async def test_settings_refuse_bad_values_and_store_nothing(changes):
    eng = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(eng)
    async with get_session(eng, user_id=SYSTEM_USER_ID) as session:
        with pytest.raises(ValueError):
            await set_freeipa_settings(session, {"max_retries": 7, **changes})
        assert (await get_freeipa_config(session)).max_retries == 3


def test_password_setting_is_a_secret():
    from txwtf.core import settings_schema

    assert settings_schema.spec_for("freeipa.password").secret
    assert not settings_schema.spec_for("freeipa.server").secret


# ---------------------------------------------------------------------------
# Errors and member results
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code,cls",
    [
        (4001, FreeIPANotFound),
        (4002, FreeIPADuplicate),
        (4202, FreeIPANoChange),
        (2100, FreeIPAAccessDenied),
        (3009, FreeIPAValidationError),
        (3007, FreeIPAValidationError),
        (1202, FreeIPAAuthError),
        (905, FreeIPAError),
    ],
)
def test_error_mapping(code, cls):
    err = error_from_response({"code": code, "name": "X", "message": "m"})
    assert type(err) is cls
    assert err.code == code and err.message == "m"
    assert str(err) == f"X ({code}): m"


def test_error_mapping_tolerates_junk():
    err = error_from_response({"code": "nope"})
    assert type(err) is FreeIPAError and err.code == 0


def test_member_result_separates_noops_from_errors():
    result = MemberResult.from_result(
        {
            "completed": 1,
            "failed": {
                "member": {
                    "user": [
                        ["alice", "This entry is already a member"],
                        ["nosuch", "no such entry"],
                    ],
                    "group": [],
                }
            },
        }
    )
    assert result.completed == 1
    assert len(result.failed) == 2
    assert result.errors() == [("member", "user", "nosuch", "no such entry")]


# ---------------------------------------------------------------------------
# Session handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_first_call_signs_in_and_sends_referer_and_version():
    fake = FakeFreeIPA()
    async with _client(fake) as c:
        assert "API version" in await c.ping()
    login, call = fake.requests
    assert login.url.path == "/ipa/session/login_password"
    assert login.headers["referer"] == "https://ipa.example.test/ipa"
    assert login.headers["accept"] == "text/plain"
    assert call.url.path == "/ipa/session/json"
    body = json.loads(call.content)
    assert body["method"] == "ping"
    assert body["params"] == [[], {"version": API_VERSION}]
    assert "ipa_session=" in call.headers["cookie"]


@pytest.mark.asyncio
async def test_session_is_reused():
    fake = FakeFreeIPA()
    async with _client(fake) as c:
        await c.ping()
        await c.whoami()
        await c.get_user("nosuch")
    assert fake.logins == 1


@pytest.mark.asyncio
async def test_expired_session_signs_in_again_once():
    fake = FakeFreeIPA()
    async with _client(fake) as c:
        await c.ping()
        fake.expire_sessions()
        assert await c.ping()
    assert fake.logins == 2
    assert fake.methods() == ["ping", "ping"]


@pytest.mark.asyncio
async def test_session_refused_twice_raises():
    fake = FakeFreeIPA()
    refuse = {"on": False}

    def handler(request):
        if refuse["on"] and request.url.path == "/ipa/session/json":
            return httpx.Response(401)
        return fake.handle(request)

    c = FreeIPAClient(_config(), transport=httpx.MockTransport(handler))
    async with c:
        await c.ping()
        refuse["on"] = True
        with pytest.raises(FreeIPAAuthError):
            await c.ping()
    assert fake.logins == 2


@pytest.mark.asyncio
async def test_a_session_the_server_hangs_up_on_signs_in_again():
    """Some servers close the connection on a cookie they can't read instead
    of answering 401; the client then signs in again once."""
    fake = FakeFreeIPA()
    dead = set()

    def handler(request):
        if request.url.path == "/ipa/session/json":
            if fake._session_of(request) in dead:
                raise httpx.RemoteProtocolError("Server disconnected")
        return fake.handle(request)

    c = FreeIPAClient(
        _config(max_retries=1), transport=httpx.MockTransport(handler), sleep=_Sleeps()
    )
    async with c:
        await c.ping()
        dead |= set(fake.sessions)
        assert await c.ping()
    assert fake.logins == 2


@pytest.mark.asyncio
async def test_a_server_that_is_down_is_not_signed_in_to_again():
    fake = FakeFreeIPA()
    async with _client(fake, max_retries=0) as c:
        await c.ping()
        fake.fail_next = [httpx.ConnectError("refused")]
        with pytest.raises(FreeIPAUnavailable):
            await c.ping()
        # A hang-up on the call and on the new sign-in: still unavailable.
        fake.fail_next = [
            httpx.RemoteProtocolError("hung up"),
            httpx.RemoteProtocolError("hung up"),
        ]
        with pytest.raises(FreeIPAUnavailable):
            await c.ping()
    assert fake.logins == 1


@pytest.mark.asyncio
async def test_bad_password_is_an_auth_error_with_the_reason():
    fake = FakeFreeIPA()
    fake.reject_reason = "password-expired"
    async with _client(fake, password="wrong") as c:
        with pytest.raises(FreeIPAAuthError) as info:
            await c.ping()
    assert info.value.reason == "password-expired"
    assert "wrong" not in str(info.value)


@pytest.mark.asyncio
async def test_address_override_sets_host_and_sni():
    seen = []
    fake = FakeFreeIPA()

    def handler(request):
        seen.append(request)
        return fake.handle(request)

    c = FreeIPAClient(
        _config(address="127.0.0.1:8443"), transport=httpx.MockTransport(handler)
    )
    async with c:
        await c.ping()
    assert all(r.url.host == "127.0.0.1" and r.url.port == 8443 for r in seen)
    assert all(r.headers["host"] == "ipa.example.test" for r in seen)
    assert all(r.extensions.get("sni_hostname") == "ipa.example.test" for r in seen)


def test_addresses():
    ok = [
        "10.0.0.5",
        "10.0.0.5:8443",
        "ipa1.example.test:443",
        "[::1]",
        "[fd00::5]:8443",
    ]
    for value in ok:
        assert freeipa._valid_address(value), value
    for value in ["[::1]:0", "[10.0.0.5]", "host:", "::1"]:
        assert not freeipa._valid_address(value), value


@pytest.mark.asyncio
async def test_nothing_secret_is_logged(caplog):
    fake = FakeFreeIPA()
    caplog.set_level(logging.DEBUG, logger="txwtf.core.freeipa")
    async with _client(fake) as c:
        await c.add_host("m1.hosts.example.test", otp="one-time-secret")
        await c.batch(
            [("host_mod", ["m1.hosts.example.test"], {"userpassword": "otp-2"})]
        )
        await c.ping()
    text = caplog.text
    assert "freeipa host_add m1.hosts.example.test -> ok" in text
    assert SECRET not in text and "one-time-secret" not in text and "otp-2" not in text
    assert "MagBearerToken" not in text


# ---------------------------------------------------------------------------
# Retries and limits
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transient_failures_are_retried_with_backoff():
    fake = FakeFreeIPA()
    sleeps = _Sleeps()
    fake.fail_next = [httpx.ConnectError("refused"), 503]
    async with _client(fake, sleeps) as c:
        assert await c.ping()
    assert len(sleeps.delays) == 2
    assert all(0 <= d <= 8 for d in sleeps.delays)


@pytest.mark.asyncio
async def test_retry_after_is_honoured():
    fake = FakeFreeIPA()
    sleeps = _Sleeps()
    fake.fail_next = [lambda r: httpx.Response(429, headers={"Retry-After": "3"})]
    async with _client(fake, sleeps) as c:
        await c.ping()
    assert sleeps.delays == [3.0]


@pytest.mark.asyncio
async def test_retries_run_out():
    fake = FakeFreeIPA()
    sleeps = _Sleeps()
    fake.fail_next = [httpx.ReadTimeout("slow")] * 4
    async with _client(fake, sleeps, max_retries=3) as c:
        with pytest.raises(FreeIPAUnavailable) as info:
            await c.ping()
    assert "ReadTimeout" in str(info.value)
    assert len(sleeps.delays) == 3

    fake.fail_next = [502, 502]
    async with _client(fake, sleeps, max_retries=1) as c:
        with pytest.raises(FreeIPAUnavailable) as info:
            await c.ping()
    assert info.value.name == "HTTP502"


@pytest.mark.asyncio
async def test_other_statuses_are_not_retried():
    fake = FakeFreeIPA()
    sleeps = _Sleeps()
    async with _client(fake, sleeps) as c:
        await c.ping()
        fake.fail_next = [500]
        with pytest.raises(FreeIPAUnavailable):
            await c.ping()
    assert sleeps.delays == []


@pytest.mark.asyncio
async def test_application_errors_are_not_retried():
    fake = FakeFreeIPA()
    sleeps = _Sleeps()
    async with _client(fake, sleeps) as c:
        with pytest.raises(FreeIPANotFound):
            await c.call("user_show", "nosuch")
    assert sleeps.delays == [] and fake.methods() == ["user_show"]


@pytest.mark.asyncio
async def test_non_json_reply_is_unavailable():
    fake = FakeFreeIPA()
    async with _client(fake) as c:
        await c.ping()
        fake.fail_next = [lambda r: httpx.Response(200, text="<html>")]
        with pytest.raises(FreeIPAUnavailable):
            await c.ping()


@pytest.mark.asyncio
async def test_concurrency_is_capped():
    import asyncio

    fake = FakeFreeIPA()
    inflight = {"now": 0, "max": 0}

    async def handler(request):
        inflight["now"] += 1
        inflight["max"] = max(inflight["max"], inflight["now"])
        await asyncio.sleep(0.01)
        inflight["now"] -= 1
        return fake.handle(request)

    c = FreeIPAClient(
        _config(max_concurrency=2), transport=httpx.MockTransport(handler)
    )
    async with c:
        await asyncio.gather(*(c.ping() for _ in range(8)))
    assert inflight["max"] == 2
    assert fake.logins == 1


# ---------------------------------------------------------------------------
# Typed operations
# ---------------------------------------------------------------------------


KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
    " alice@laptop"
)


@pytest.mark.asyncio
async def test_users():
    fake = FakeFreeIPA()
    async with _client(fake) as c:
        assert await c.get_user("alice") is None
        user = await c.add_user(
            "alice",
            first="Alice",
            last="Liddell",
            mail=["a@x.test"],
            ssh_public_keys=[KEY],
            userclass=["txwtf-managed"],
        )
        assert user.uid == "alice" and user.uidnumber and not user.disabled
        assert user.ssh_public_keys == [KEY]
        # The keys, cn and userclass come back only with all=True.
        plain = await c.get_user("alice")
        assert plain.ssh_public_keys == [] and plain.userclass == []
        full = await c.get_user("alice", all=True)
        assert full.ssh_public_keys == [KEY] and full.userclass == ["txwtf-managed"]
        assert (await c.find_users(uid="alice", all=True))[0].cn == "Alice Liddell"
        with pytest.raises(FreeIPADuplicate):
            await c.add_user("alice", first="A", last="L")
        # A name a group holds: FreeIPA's ManagedGroupExistsError (4024).
        with pytest.raises(FreeIPADuplicate) as info:
            await c.add_user("editors", first="A", last="L")
        assert info.value.code == 4024

        assert await c.modify_user("alice", cn="Alice L") is True
        assert await c.modify_user("alice", cn="Alice L") is False
        assert await c.set_user_ssh_keys("alice", []) is True
        assert (await c.get_user("alice", all=True)).ssh_public_keys == []

        assert await c.disable_user("alice") is True
        assert await c.disable_user("alice") is False
        assert (await c.get_user("alice")).disabled is True
        assert await c.enable_user("alice") is True
        assert await c.enable_user("alice") is False

        found = await c.find_users(in_group="ipausers")
        assert [u.uid for u in found] == ["alice"]

        assert await c.delete_user("alice") is True
        assert await c.delete_user("alice") is False
        assert (await c.get_user("alice")).preserved is True
    sent = dict((m, o) for m, _, o in fake.calls)
    assert sent["user_del"]["preserve"] is True


@pytest.mark.asyncio
async def test_groups_and_members():
    fake = FakeFreeIPA()
    async with _client(fake) as c:
        await c.add_user("alice", first="A", last="L")
        group, created = await c.ensure_group("txwtf-ops", description="ops")
        assert created and group.gidnumber
        group, created = await c.ensure_group("txwtf-ops")
        assert not created

        res = await c.add_group_members("txwtf-ops", users=["alice"])
        assert res.completed == 1
        res = await c.add_group_members("txwtf-ops", users=["alice"])
        assert res.completed == 0 and res.errors() == []
        with pytest.raises(FreeIPAMemberError) as info:
            await c.add_group_members("txwtf-ops", users=["nosuch"])
        assert info.value.failures == [("member", "user", "nosuch", "no such entry")]
        res = await c.add_group_members("txwtf-ops", users=["nosuch"], strict=False)
        assert res.errors()
        assert (await c.get_group("txwtf-ops")).users == ["alice"]

        res = await c.remove_group_members(
            "txwtf-ops", users=["alice", "bob"], strict=False
        )
        assert res.completed == 1
        assert await c.add_group_members("txwtf-ops") == MemberResult()

        nonposix, _ = await c.ensure_group("txwtf-np", posix=False)
        assert nonposix.gidnumber is None
        assert await c.delete_group("txwtf-np") is True
        assert await c.delete_group("txwtf-np") is False


@pytest.mark.asyncio
async def test_ensure_group_survives_a_race():
    fake = FakeFreeIPA()
    async with _client(fake) as c:
        orig = fake._group_add

        def racing_add(args, opts):
            orig(args, opts)  # someone else made it first
            return orig(args, opts)

        fake._group_add = racing_add
        group, created = await c.ensure_group("txwtf-race")
    assert group.cn == "txwtf-race" and created is False


@pytest.mark.asyncio
async def test_hosts_and_enrollment_passwords():
    fake = FakeFreeIPA()
    fqdn = "m1.hosts.example.test"
    async with _client(fake) as c:
        host, otp = await c.add_host(fqdn, description="txwtf machine 1")
        assert host.fqdn == fqdn and otp and host.has_password and not host.has_keytab
        assert fake.calls[-1][2]["random"] is True
        assert fake.calls[-1][2]["force"] is True

        host2, otp2 = await c.add_host("m2.hosts.example.test", otp="chosen-otp")
        assert otp2 == "chosen-otp"
        assert "random" not in fake.calls[-1][2]

        new = await c.reset_host_otp(fqdn)
        assert new and new != otp
        assert await c.reset_host_otp(fqdn, otp="mine") == "mine"

        fake.enroll(fqdn)
        assert (await c.get_host(fqdn)).has_keytab
        with pytest.raises(FreeIPAValidationError):
            await c.reset_host_otp(fqdn)

        group, created = await c.ensure_hostgroup("txwtf-machines", description="x")
        assert created
        await c.add_hostgroup_members("txwtf-machines", hosts=[fqdn])
        assert (await c.get_host(fqdn)).hostgroups == ["txwtf-machines"]
        await c.remove_hostgroup_members("txwtf-machines", hosts=[fqdn])
        assert (await c.ensure_hostgroup("txwtf-machines"))[1] is False

        assert await c.disable_host(fqdn) is True
        assert await c.disable_host(fqdn) is False
        assert await c.delete_host(fqdn) is True
        assert await c.delete_host(fqdn) is False
        assert await c.get_host(fqdn) is None


@pytest.mark.asyncio
async def test_hbac_rules():
    fake = FakeFreeIPA()
    fqdn = "m1.hosts.example.test"
    async with _client(fake) as c:
        await c.add_user("alice", first="A", last="L")
        await c.ensure_group("txwtf-ops")
        await c.add_host(fqdn)
        rule = await c.add_hbacrule("txwtf-m1", description="machine 1")
        assert rule.enabled and rule.users == []

        res = await c.add_hbacrule_members(
            "txwtf-m1",
            users=["alice"],
            groups=["txwtf-ops"],
            hosts=[fqdn],
            services=["sshd", "login", "sudo", "sudo-i"],
        )
        assert res.completed == 7
        assert [m for m, _, _ in fake.calls[-3:]] == [
            "hbacrule_add_user",
            "hbacrule_add_host",
            "hbacrule_add_service",
        ]
        res = await c.add_hbacrule_members("txwtf-m1", users=["alice"])
        assert res.completed == 0 and res.errors() == []

        rule = await c.get_hbacrule("txwtf-m1")
        assert rule.users == ["alice"] and rule.groups == ["txwtf-ops"]
        assert rule.hosts == [fqdn] and set(rule.services) == {
            "sshd",
            "login",
            "sudo",
            "sudo-i",
        }
        await c.remove_hbacrule_members("txwtf-m1", users=["alice"])
        assert (await c.get_hbacrule("txwtf-m1")).users == []

        allow_all = await c.get_hbacrule("allow_all")
        assert allow_all.enabled and allow_all.usercategory == "all"
        with pytest.raises(FreeIPAMemberError):
            await c.add_hbacrule_members("txwtf-m1", services=["nosuch"])

        assert await c.disable_hbacrule("txwtf-m1") is True
        assert (await c.get_hbacrule("txwtf-m1")).enabled is False
        assert await c.enable_hbacrule("txwtf-m1") is True
        assert (await c.get_hbacrule("txwtf-m1")).enabled is True
        assert [r.cn for r in await c.find_hbacrules("txwtf-")] == ["txwtf-m1"]
        assert await c.delete_hbacrule("txwtf-m1") is True
        assert await c.delete_hbacrule("txwtf-m1") is False
        assert await c.get_hbacrule("txwtf-m1") is None


@pytest.mark.asyncio
async def test_sudo_rules():
    fake = FakeFreeIPA()
    fqdn = "m1.hosts.example.test"
    async with _client(fake) as c:
        await c.add_user("alice", first="A", last="L")
        await c.add_host(fqdn)
        rule = await c.add_sudorule(
            "txwtf-m1",
            cmdcategory="all",
            runasusercategory="all",
            runasgroupcategory="all",
        )
        assert rule.cmdcategory == "all" and rule.runasusercategory == "all"
        await c.add_sudorule_members("txwtf-m1", users=["alice"], hosts=[fqdn])
        assert await c.add_sudorule_option("txwtf-m1", "!authenticate") is True
        assert await c.add_sudorule_option("txwtf-m1", "!authenticate") is False
        rule = await c.get_sudorule("txwtf-m1")
        assert rule.users == ["alice"] and rule.hosts == [fqdn]
        assert rule.options == ["!authenticate"]
        assert await c.remove_sudorule_option("txwtf-m1", "!authenticate") is True
        assert await c.remove_sudorule_option("txwtf-m1", "!authenticate") is False
        await c.remove_sudorule_members("txwtf-m1", users=["alice"], hosts=[fqdn])
        assert (await c.get_sudorule("txwtf-m1")).users == []
        assert [r.cn for r in await c.find_sudorules("txwtf-")] == ["txwtf-m1"]
        assert await c.delete_sudorule("txwtf-m1") is True
        assert await c.delete_sudorule("txwtf-m1") is False
        assert await c.get_sudorule("txwtf-m1") is None


@pytest.mark.asyncio
async def test_batch_keeps_successes_beside_failures():
    fake = FakeFreeIPA()
    async with _client(fake) as c:
        await c.add_user("alice", first="A", last="L")
        out = await c.batch(
            [
                ("user_show", ["alice"], {}),
                ("user_show", ["nosuch"], {}),
            ]
        )
        assert await c.batch([]) == []
    assert out[0]["result"]["uid"] == ["alice"]
    assert isinstance(out[1], FreeIPANotFound)
    sent = fake.calls[-1]
    assert sent[0] == "batch"
    assert all(item["params"][1]["version"] == API_VERSION for item in sent[1])


@pytest.mark.asyncio
async def test_server_info_and_health():
    fake = FakeFreeIPA()
    async with _client(fake) as c:
        assert await c.server_api_version() == "2.257"
        assert (await c.get_config())["ipamaxusernamelength"] == ["32"]
        health = await c.health_check()
    assert health["ok"] is True and health["principal"] == "txwtf-sync"

    async with _client(fake, password="wrong") as c:
        health = await c.health_check()
    assert health["ok"] is False and health["error_name"] == "AuthenticationError"
    assert health["reason"] == "invalid-password"


@pytest.mark.asyncio
async def test_raw_call_drops_none_options_and_keeps_given_version():
    fake = FakeFreeIPA()
    async with _client(fake) as c:
        await c.call("user_find", "", in_group=None, version="2.230")
    assert fake.calls[-1][2] == {"version": "2.230"}
