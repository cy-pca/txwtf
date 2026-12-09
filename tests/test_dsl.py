"""
TX.WTF's verbs in state_exec programs (txwtf.dsl; docs/roadmap/LIBCVC_INTEGRATION.md,
LC1): the same programs through the core backend (the API's core calls, in the
caller's session) and the client backend (the API itself), with the same results
and the same refusals.
"""

import asyncio
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager

from txwtf.api import create_app
from txwtf.client import TxwtfClient
from txwtf.core import gen_user, register_user
from txwtf.core.bank import Bank
from txwtf.core.db import get_session
from txwtf.core.errors import PermissionError as CorePermissionError
from txwtf.cvc import DslError
from txwtf.dsl import VERBS, ClientBackend, CoreBackend, natives, run


def test_the_verbs():
    assert VERBS == [
        "bank-accounts",
        "bank-balance",
        "bank-currencies",
        "bank-ledger",
        "bank-transfer",
        "market-cancel-order",
        "market-last-price",
        "market-limit-order",
        "market-orders",
    ]
    assert sorted(natives(object())) == VERBS


@pytest_asyncio.fixture
async def world():
    """An app with two users, an account each, a currency, and 100 of it in alice's
    account. Yields a dict: app, engine, the users, their accounts and the symbol."""
    app = create_app()
    async with LifespanManager(app, startup_timeout=90, shutdown_timeout=60) as m:
        engine = app._engine
        sym = f"GLD{uuid4().hex[:6].upper()}"
        users = {}
        for who in ("alice", "bob"):
            fake = gen_user()
            async with get_session(engine) as session:
                user = await register_user(
                    session,
                    fake.username,
                    fake.password,
                    fake.password,
                    fake.name,
                    fake.email,
                    add_user_to_default_group=True,  # a user's own bank rights
                )
                # An account named for a user is that user's.
                account = await Bank(session).account(fake.username)
            users[who] = {"fake": fake, "id": user.id, "account": account}
        async with get_session(engine) as session:
            bank = Bank(session)
            await bank.set_currency_description(sym, "Gold")
            mint = await bank.account(f"mint_{uuid4().hex[:8]}")
            await bank.allow_negative(mint, sym, True, Decimal(1000))
            await bank.transfer(mint, users["alice"]["account"], Decimal(100), sym)
        yield {"app": m.app, "engine": engine, "sym": sym, **users}
        await engine.dispose()


async def _client(world, who):
    client = TxwtfClient("http://test")
    client.client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=world["app"]), base_url="http://test"
    )
    fake = world[who]["fake"]
    await client.login(fake.username, fake.password)
    return client


async def _both(world, who, src):
    """``src`` as ``who``, through each backend: (core's result, the client's)."""
    core = await run(src, CoreBackend(world["engine"], world[who]["id"]))
    client = await _client(world, who)
    try:
        api = await run(src, ClientBackend(client))
    finally:
        await client.close()
    return core, api


async def test_accounts_currencies_and_balance(world):
    a, sym = world["alice"]["account"], world["sym"]
    core, api = await _both(world, "alice", "(bank-accounts)")
    assert core == api == f"({a})"
    core, api = await _both(world, "alice", f'(bank-balance {a} "{sym}")')
    assert core == api and Decimal(core) == 100
    core, api = await _both(world, "alice", "(bank-currencies)")
    assert core == api and sym in core


async def test_transfer_then_ledger(world):
    a, b, sym = world["alice"]["account"], world["bob"]["account"], world["sym"]
    src = f"""
      (bank-transfer {a} {b} "12.5" "{sym}")
      (bank-transfer {a} {b} 10 "{sym}")
      (list (bank-balance {a} "{sym}") (length (bank-ledger {a} "{sym}")))"""
    core = await run(src, CoreBackend(world["engine"], world["alice"]["id"]))
    client = await _client(world, "alice")
    try:
        api = await run(src, ClientBackend(client))
        ledger = await run(
            f'(get-attr (nth (bank-ledger {a} "{sym}") 0) "currency_id")',
            ClientBackend(client),
        )
    finally:
        await client.close()
    # Each run moved 22.5: the core's first, then the API's.
    assert Decimal(core.split('"')[1]) == Decimal("77.5")
    assert Decimal(api.split('"')[1]) == Decimal("55.0")
    assert core.endswith(" 3)") and api.endswith(" 5)")  # the mint, then 2 and 4 out
    assert ledger.isdigit()
    core, api = await _both(world, "bob", f'(bank-balance {b} "{sym}")')
    assert core == api and Decimal(core) == 45


async def test_the_callers_permissions_apply(world):
    """bob can't move alice's money, by either way in; the program catches the
    refusal, and an uncaught one ends it."""
    a, b, sym = world["alice"]["account"], world["bob"]["account"], world["sym"]
    src = f"""(try (bank-transfer {a} {b} 1 "{sym}")
                (catch (PythonError e) "refused"))"""
    core, api = await _both(world, "bob", src)
    assert core == api == "refused"
    # Uncaught, each way in raises its own refusal: the core's PermissionError,
    # and the API's answer for it (map_txwtf_errors maps AccessDenied to 401).
    with pytest.raises(CorePermissionError):
        await run(
            f'(bank-transfer {a} {b} 1 "{sym}")',
            CoreBackend(world["engine"], world["bob"]["id"]),
        )
    client = await _client(world, "bob")
    try:
        with pytest.raises(httpx.HTTPStatusError) as e:
            await run(f'(bank-transfer {a} {b} 1 "{sym}")', ClientBackend(client))
        assert e.value.response.status_code == 401
    finally:
        await client.close()
    core, api = await _both(world, "alice", f'(bank-balance {a} "{sym}")')
    assert Decimal(core) == Decimal(api) == 100


async def test_market_verbs(world):
    a, sym = world["alice"]["account"], world["sym"]
    other = f"SLV{uuid4().hex[:6].upper()}"
    async with get_session(world["engine"]) as session:
        await Bank(session).set_currency_description(other, "Silver")
    src = f"""
      (set o (market-limit-order {a} "{sym}" "{other}" "10" "20"))
      (set before (length (market-orders {a})))
      (market-cancel-order (get-attr o "id"))
      (list before (market-last-price "{sym}" "{other}"))"""
    core = await run(src, CoreBackend(world["engine"], world["alice"]["id"]))
    assert core == "(1 nil)"  # one open order, and no trade yet
    client = await _client(world, "alice")
    try:
        api = await run(src, ClientBackend(client))
    finally:
        await client.close()
    assert api == core


async def test_arguments_are_checked(world):
    backend = CoreBackend(world["engine"], world["alice"]["id"])
    a, sym = world["alice"]["account"], world["sym"]
    for src, why in [
        (f'(bank-balance "{a}" "{sym}")', "account is an int"),
        (f"(bank-balance {a} 7)", "currency is a string"),
        (f'(bank-transfer {a} {a} true "{sym}")', "amount is a string or a number"),
        (f'(bank-transfer {a} {a} "lots" "{sym}")', "is not an amount"),
        (f'(bank-transfer {a} {a} "NaN" "{sym}")', "is not an amount"),
        (f'(bank-transfer {a} {a} "0" "{sym}")', "must be positive"),
        (f'(bank-transfer {a} {a} -5 "{sym}")', "must be positive"),
    ]:
        with pytest.raises((TypeError, ValueError, DslError), match=why):
            await run(src, backend)


def test_core_backend_acts_only_for_a_user():
    for bad, err in [
        (0, ValueError),  # SYSTEM_USER_ID: its sessions skip the permission checks
        (-1, ValueError),
        (None, TypeError),
        (True, TypeError),
        ("7", TypeError),
    ]:
        with pytest.raises(err):
            CoreBackend(object(), bad)


async def test_two_users_at_once(world):
    """Programs of two users, run together, each act as their own user only."""
    a, b, sym = world["alice"]["account"], world["bob"]["account"], world["sym"]
    async with get_session(world["engine"]) as session:
        bank = Bank(session)
        mint = await bank.account(f"mint_{uuid4().hex[:8]}")
        await bank.allow_negative(mint, sym, True, Decimal(1000))
        await bank.transfer(mint, b, Decimal(50), sym)
    alice = CoreBackend(world["engine"], world["alice"]["id"])
    bob = CoreBackend(world["engine"], world["bob"]["id"])
    pay = '(set i 0) (while (< i {n}) (begin (bank-transfer {src} {dst} "{amt}" "{sym}") (set i (+ i 1)))) i'
    peek = f"""(try (bank-balance {a} "{sym}") (catch (PythonError e) "refused"))"""
    results = await asyncio.gather(
        run(pay.format(n=10, src=a, dst=b, amt="1", sym=sym), alice),
        run(pay.format(n=5, src=b, dst=a, amt="2", sym=sym), bob),
        run(peek, bob),
        run(peek, alice),
    )
    assert results[:3] == ["10", "5", "refused"]
    assert Decimal(results[3]) > 0
    core, _ = await _both(world, "alice", f'(bank-balance {a} "{sym}")')
    assert Decimal(core) == 100
    core, _ = await _both(world, "bob", f'(bank-balance {b} "{sym}")')
    assert Decimal(core) == 50
