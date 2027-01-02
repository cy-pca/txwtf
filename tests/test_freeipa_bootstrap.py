"""
txwtf.core.freeipa_bootstrap and ``txwtf freeipa bootstrap``: the runbook as
code (FREEIPA_INTEGRATION.md, F3), against tests.freeipa_fake.FakeFreeIPA.
The real server's run is tests/test_freeipa_integration.py's.
"""

import asyncio
import os

import pytest
from click.testing import CliRunner

from tests.freeipa_fake import FakeFreeIPA
from txwtf.core import freeipa_bootstrap as boot
from txwtf.core.freeipa import (
    FreeIPAAuthError,
    FreeIPAClient,
    FreeIPAConfig,
    FreeIPAError,
)

ADMIN_PW = "fake-admin-password"


def _fake():
    return FakeFreeIPA(username="admin", password=ADMIN_PW)


def _admin(**kw):
    base = dict(
        enabled=True, server="ipa.example.test", username="admin", password=ADMIN_PW
    )
    base.update(kw)
    return FreeIPAConfig(**base)


async def test_bootstrap_makes_the_account_and_converges():
    fake = _fake()
    result = await boot.bootstrap_service_account(_admin(), transport=fake.transport())
    assert result.username == "txwtf-sync"
    assert result.password and result.password not in repr(result)
    assert "txwtf-sync" in fake.users
    role = fake.roles[boot.SYNC_ROLE]
    assert role["privileges"] == set(boot.SYNC_PRIVILEGES)
    assert role["members"] == {"txwtf-sync"}
    assert fake.groups[boot.SERVICE_GROUP]["member_user"] == ["txwtf-sync"]
    assert "gidnumber" not in fake.groups[boot.SERVICE_GROUP]
    assert fake.pwpolicies[boot.SERVICE_GROUP]["krbmaxpwdlife"] == ["0"]
    # The account set its own password: not expired, and it signs in with it.
    assert fake.passwords["txwtf-sync"] == [result.password, False]
    assert fake.users["txwtf-sync"]["krbpasswordexpiration"] == ["20991231000000Z"]
    assert result.steps[-1] == "signed in as txwtf-sync"
    assert any("added" in step for step in result.steps)

    again = await boot.bootstrap_service_account(_admin(), transport=fake.transport())
    assert again.password != result.password
    assert fake.passwords["txwtf-sync"] == [again.password, False]
    assert "user txwtf-sync: kept" in again.steps
    assert any(
        step.startswith("password policy") and "kept" in step for step in again.steps
    )


async def test_a_taken_priority_is_skipped():
    fake = _fake()
    fake.groups["other"] = {"cn": ["other"]}
    fake.pwpolicies["other"] = {
        "cn": ["other"],
        "cospriority": ["10"],
        "krbmaxpwdlife": ["90"],
    }
    result = await boot.bootstrap_service_account(
        _admin(), password="chosen-password-123", transport=fake.transport()
    )
    assert fake.pwpolicies[boot.SERVICE_GROUP]["cospriority"] == ["11"]
    assert result.password == "chosen-password-123"


async def test_a_refused_privilege_stops_it():
    fake = _fake()
    fake.PRIVILEGES = ("User Administrators",)
    with pytest.raises(FreeIPAError, match="privileges refused"):
        await boot.bootstrap_service_account(_admin(), transport=fake.transport())


async def test_a_wrong_admin_password_is_an_auth_error():
    fake = _fake()
    with pytest.raises(FreeIPAAuthError):
        await boot.bootstrap_service_account(
            _admin(password="wrong"), transport=fake.transport()
        )
    assert "txwtf-sync" not in fake.users


async def test_change_password_refusals():
    fake = _fake()
    fake.users["ada"] = {"uid": ["ada"], "givenname": ["A"], "sn": ["L"]}
    fake.passwords["ada"] = ["temporary-1", True]
    async with FreeIPAClient(_admin(), transport=fake.transport()) as c:
        with pytest.raises(FreeIPAAuthError) as info:
            await c.change_password("ada", "not-it", "a-new-password")
        assert info.value.reason == "invalid-password"
        with pytest.raises(FreeIPAAuthError) as info:
            await c.change_password("ada", "temporary-1", "short")
        assert info.value.reason == "policy-error" and "too short" in str(info.value)
        await c.change_password("ada", "temporary-1", "a-new-password")
    assert fake.passwords["ada"] == ["a-new-password", False]


def _connection(tmp_path, **extra):
    d = tmp_path / "handoff"
    d.mkdir()
    lines = {
        "IPA_DOMAIN": "ipa.example.test",
        "IPA_REALM": "IPA.EXAMPLE.TEST",
        "IPA_SERVERS": '"ipa1.ipa.example.test ipa2.ipa.example.test"',
        "IPA_SERVER_IPS": '"10.20.30.10 10.20.30.11"',
        "IPA_CA_CERT": "/somewhere/else/ca.crt",
    }
    lines.update(extra)
    (d / "freeipa.env").write_text(
        "# FreeIPA deployment lab (written by freeipa-vm)\n"
        + "".join(f"{k}={v}\n" for k, v in lines.items())
    )
    (d / "ca.crt").write_text("-----BEGIN CERTIFICATE-----\n")
    return d


def test_connection_settings(tmp_path):
    d = _connection(tmp_path)
    values = boot.read_connection(str(d))
    assert values["IPA_SERVERS"] == "ipa1.ipa.example.test ipa2.ipa.example.test"
    # A CA path that isn't there falls back to the one beside freeipa.env.
    assert values["IPA_CA_CERT"] == str(d / "ca.crt")
    assert boot.connection_settings(values) == {
        "server": "ipa1.ipa.example.test",
        "address": "10.20.30.10:443",
        "ca_file": str(d / "ca.crt"),
        "host_domain": "ipa.example.test",
    }
    with pytest.raises(ValueError):
        boot.connection_settings({"IPA_DOMAIN": "x.test"})


def test_the_cli_bootstraps_and_stores_the_settings(tmp_path, monkeypatch):
    from txwtf.__main__ import root
    from txwtf.core import freeipa_bootstrap
    from txwtf.core.db import SYSTEM_USER_ID, get_engine, get_session, init_db
    from txwtf.core.freeipa import get_freeipa_config

    fake = FakeFreeIPA(
        server="ipa1.ipa.example.test", username="admin", password=ADMIN_PW
    )
    monkeypatch.setattr(freeipa_bootstrap, "_transport", fake.transport())
    db = tmp_path / "txwtf.db"
    url = f"sqlite+aiosqlite:///{db}"

    async def make_db():
        engine = get_engine(url)
        await init_db(engine)
        await engine.dispose()

    asyncio.run(make_db())
    pw = tmp_path / "admin.pw"
    pw.write_text(ADMIN_PW + "\n")
    os.chmod(pw, 0o600)
    d = _connection(tmp_path)

    result = CliRunner().invoke(
        root,
        [
            "freeipa",
            "bootstrap",
            "--connection",
            str(d),
            "--admin-password-file",
            str(pw),
            "--enable",
            "--db-url",
            url,
        ],
    )
    assert result.exit_code == 0, result.output
    assert "signed in as txwtf-sync" in result.output
    assert "password_configured=True" in result.output
    assert fake.passwords["txwtf-sync"][0] not in result.output
    assert ADMIN_PW not in result.output

    async def read():
        engine = get_engine(url)
        async with get_session(engine, user_id=SYSTEM_USER_ID) as s:
            cfg = await get_freeipa_config(s)
        await engine.dispose()
        return cfg

    cfg = asyncio.run(read())
    assert cfg.enabled and cfg.server == "ipa1.ipa.example.test"
    assert cfg.address == "10.20.30.10:443" and cfg.username == "txwtf-sync"
    assert cfg.password == fake.passwords["txwtf-sync"][0]

    result = CliRunner().invoke(
        root, ["freeipa", "bootstrap", "--db-url", url], input="x\n"
    )
    assert result.exit_code != 0 and "--connection or --server" in result.output
