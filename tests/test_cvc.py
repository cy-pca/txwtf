"""
txwtf.cvc in plain mode (docs/roadmap/LIBCVC_INTEGRATION.md, LC0): the mode, the
private tree, and state_exec programs under their limits with natives.

Hosted mode, under pycvc.ariadne.testing.ServerHarness, is tests/test_arisrvx.py's.
"""

import asyncio
import threading

import pytest

import txwtf.cvc
from txwtf.cvc import DslError, DslLimitError, DslPolicy, PlainTree, run_dsl


@pytest.fixture(autouse=True)
def _plain_mode():
    txwtf.cvc.attach(None)
    yield
    txwtf.cvc.attach(None)


def test_plain_mode_has_no_relay():
    assert txwtf.cvc.mode() == "plain"
    assert txwtf.cvc.relay() is None
    tree = txwtf.cvc.tree()
    assert isinstance(tree, PlainTree)
    assert txwtf.cvc.tree() is tree  # one tree a process


def test_attach_makes_the_host_the_tree():
    host = object()
    txwtf.cvc.attach(host)
    assert txwtf.cvc.mode() == "hosted"
    assert txwtf.cvc.relay() is host
    assert txwtf.cvc.tree() is host
    txwtf.cvc.attach(None)
    assert txwtf.cvc.mode() == "plain"


def test_plain_tree_scalars():
    t = PlainTree()
    t.set("site.title", "TX.WTF")
    t["site.users"] = 12
    t.set("site.open", True)
    t.set("site.ratio", 0.25)
    t.set("/site.note", None)
    assert t.get("site.title") == "TX.WTF"
    assert t["site.users"] == "12"
    assert t.get_int("site.users") == 12
    assert t.get("site.open") == "1" and t.get_bool("site.open") is True
    assert t.get_float("site.ratio") == 0.25
    assert t.get("site.note") == ""
    assert t.get("site.missing") is None and "site.missing" not in t
    assert t.get("site.missing", "x") == "x"
    with pytest.raises(KeyError):
        t["site.missing"]
    with pytest.raises(TypeError):
        t.set("site.bad", object())
    with pytest.raises(ValueError):
        t.set("...", "x")


def test_plain_tree_subtrees_replace_and_read_back():
    t = PlainTree()
    t.set("svc", {"name": "a", "tags": ["x", "y", "z"], "n": 3})
    assert t.get_tree("svc") == {"name": "a", "tags": ["x", "y", "z"], "n": "3"}
    assert t.get("svc.tags") == "3"
    # A later tree replaces the subtree: children it doesn't name are removed.
    t.set_tree("svc", {"name": "b", "tags": ["q"]})
    assert t.get_tree("svc") == {"name": "b", "tags": ["q"]}
    assert t.get_tree("nothing") is None
    t.set_many({"a": 1, "b": "two"}, prefix="m")
    assert t.get_tree("m") == {"a": "1", "b": "two"}
    with pytest.raises(ValueError):
        t.set_tree("svc", {"a.b": 1})


def test_plain_tree_writes_what_a_host_writes():
    """The same values give the same text in either mode, so code that takes tree()
    reads back the same thing hosted (pycvc.ariadne.Host) and plain."""
    from pycvc.ariadne import _format, _tree

    for v in ("s", "", 0, -7, 2**40, True, False, 0.1, 1e300, float("inf"), None):
        assert txwtf.cvc._text(v) == _format(v), v
    assert _tree({"a": [1, True], "b": None})  # what set_tree is modelled on


# -- run_dsl --------------------------------------------------------------------------


async def test_run_dsl_returns_the_printed_result():
    assert await run_dsl("(+ 1 2)") == "3"
    assert await run_dsl('"text"') == "text"
    assert await run_dsl("(list 1 2 3)") == "(1 2 3)"
    # Top-level forms run in order; the last one's value is the result.
    assert await run_dsl("(set x 20)\n(+ x 22)") == "42"
    # A comment on the last line doesn't swallow the end of the program.
    assert await run_dsl("(+ 1 1) ; two") == "2"
    assert await run_dsl("") == ""


async def test_run_dsl_runs_off_the_event_loop():
    """The loop keeps running while a program runs."""
    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.001)

    t = asyncio.create_task(tick())
    try:
        src = "(begin (set n 0) (while (< n 100000) (set n (+ n 1))) n)"
        assert await run_dsl(src) == "100000"
    finally:
        t.cancel()
    assert ticks > 1


async def test_each_run_is_fresh_and_its_tree_its_own():
    txwtf.cvc.tree().set("site.secret_thing", "visible?")
    assert await run_dsl('(state-set "mine" "1")') is not None
    # Nothing carries over: not the tree, not a definition.
    assert await run_dsl('(state-get "mine")') == ""
    assert await run_dsl('(state-get "site.secret_thing")') == ""
    await run_dsl("(set leftover 1)")
    with pytest.raises(DslError, match="leftover"):
        await run_dsl("leftover")
    # And the program never wrote TX.WTF's tree.
    assert txwtf.cvc.tree().get("mine") is None


async def test_syntax_and_dsl_errors():
    with pytest.raises(DslError, match="syntax error"):
        await run_dsl("(+ 1 2")
    with pytest.raises(DslError, match="no-such-function"):
        await run_dsl("(no-such-function 1)")
    with pytest.raises(DslError, match="boom"):
        await run_dsl('(error "boom")')
    with pytest.raises(TypeError):
        await run_dsl(b"(+ 1 2)")


@pytest.mark.parametrize(
    "policy,src,limit",
    [
        (DslPolicy(max_steps=5000), "(while true (set x 1))", "max_steps_exceeded"),
        (
            DslPolicy(max_time=0.2),
            "(begin (set n 0) (while (< n 1000000000) (set n (+ n 1))))",
            "time_limit_exceeded",
        ),
        (
            DslPolicy(max_memory=100_000),
            "(begin (set l (list)) (while true (set l (cons"
            ' "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" l))))',
            "memory_limit_exceeded",
        ),
    ],
)
async def test_limits_stop_a_program(policy, src, limit):
    with pytest.raises(DslLimitError) as e:
        await run_dsl(src, policy)
    assert e.value.limit == limit


async def test_a_program_cant_close_its_way_out_of_the_limits():
    """Its parens can end the wrapping form, but the limits are already on, and
    calling the limits native again changes nothing."""
    policy = DslPolicy(max_steps=5000)
    with pytest.raises(DslLimitError):
        await run_dsl(") (while true (set x 1)) (", policy)
    with pytest.raises(DslLimitError):
        await run_dsl("(__txwtf_limits__) (while true (set x 1))", policy)


def test_policy_limits_must_be_positive():
    for bad in ({"max_steps": 0}, {"max_time": -1.0}, {"max_memory": 0}):
        with pytest.raises(ValueError):
            DslPolicy(**bad)


async def test_natives_run_on_the_callers_loop():
    loop_thread = threading.get_ident()
    seen = []

    async def lookup(account, symbol):
        seen.append(threading.get_ident())
        await asyncio.sleep(0)
        return {"account": account, "symbol": symbol, "amount": "12.50"}

    out = await run_dsl(
        '(get-attr (lookup 7 "USD") "amount")', natives={"lookup": lookup}
    )
    assert out == "12.50"
    assert seen == [loop_thread]


async def test_a_natives_error_is_catchable_and_else_raised_as_itself():
    async def deny(*_):
        raise PermissionError("not yours")

    natives = {"deny": deny}
    caught = await run_dsl(
        '(try (deny 1) (catch (PythonError e) (get-attr e "message")))',
        natives=natives,
    )
    assert "not yours" in caught
    with pytest.raises(PermissionError, match="not yours"):
        await run_dsl("(deny 1)", natives=natives)


async def test_a_slow_native_times_out():
    async def slow():
        await asyncio.sleep(30)

    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        await run_dsl("(slow)", DslPolicy(native_timeout=0.2), natives={"slow": slow})


async def test_natives_must_be_async():
    with pytest.raises(TypeError, match="async"):
        await run_dsl("(f)", natives={"f": lambda: 1})


async def test_programs_run_concurrently():
    async def ident(n):
        await asyncio.sleep(0.01)
        return n

    srcs = [f"(ident {i})" for i in range(8)]
    outs = await asyncio.gather(*(run_dsl(s, natives={"ident": ident}) for s in srcs))
    assert outs == [str(i) for i in range(8)]
