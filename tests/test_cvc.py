"""
txwtf.cvc in plain mode (docs/roadmap/LIBCVC_INTEGRATION.md, LC0): the mode, the
private tree, and state_exec programs under their limits with natives.

Hosted mode, under pycvc.ariadne.testing.ServerHarness, is tests/test_arisrvx.py's.
"""

import asyncio
import subprocess
import sys
import threading
import time

import pytest

import txwtf.cvc
from txwtf.cvc import (
    RUN_INTRINSICS,
    DslError,
    DslLimitError,
    DslPolicy,
    PlainTree,
    refused_intrinsics,
    run_dsl,
)

LOOP = "(while true (set x 1))"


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


def test_pycvc_loads_on_first_use():
    """Importing txwtf.cvc, or the app, doesn't load pycvc; require() does."""
    code = (
        "import sys, txwtf.cvc, txwtf.api\n"
        "assert 'pycvc' not in sys.modules\n"
        "assert txwtf.cvc.mode() == 'plain'\n"
        "txwtf.cvc.require()\n"
        "assert 'pycvc' in sys.modules\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=120)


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


def test_plain_tree_writes_the_text_a_host_writes():
    """pycvc.ariadne.Host.set's text for each kind of value (its _format), so code
    that takes tree() reads back the same thing in either mode."""
    t = PlainTree()
    cases = [
        ("s", "s"),
        ("", ""),
        (0, "0"),
        (-7, "-7"),
        (2**40, "1099511627776"),
        (True, "1"),
        (False, "0"),
        (0.1, "0.1"),
        (1e300, "1e+300"),
        (float("inf"), "inf"),
        (None, ""),
    ]
    for i, (value, text) in enumerate(cases):
        t.set(f"v.{i}", value)
        assert t.get(f"v.{i}") == text, value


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
    """The loop keeps ticking while a program runs: about once a millisecond."""
    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.001)

    t = asyncio.create_task(tick())
    try:
        start = time.monotonic()
        src = "(begin (set n 0) (while (< n 100000) (set n (+ n 1))) n)"
        assert await run_dsl(src) == "100000"
        took = time.monotonic() - start
    finally:
        t.cancel()
    assert took > 0.1  # long enough to tell
    assert ticks > took * 1000 / 10, (ticks, took)  # a tenth of the ideal, at least


async def test_each_run_is_fresh_and_private():
    """A program's tree is a fresh app's, with nothing of TX.WTF's in it, and it
    can't write it; nothing carries over from one run to the next."""
    txwtf.cvc.tree().set("site.secret_thing", "visible?")
    assert await run_dsl('(state-get "site.secret_thing")') == ""
    assert await run_dsl('(state-exists "site.secret_thing")') == "#f"
    await run_dsl("(set leftover 1)")
    with pytest.raises(DslError, match="leftover"):
        await run_dsl("leftover")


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
        (DslPolicy(max_steps=5000), LOOP, "max_steps_exceeded"),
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


async def test_the_limits_go_on_before_the_program_can_run():
    """Its parens can close the form the limits call opens, but the limits are on by
    then, and calling the limits native again changes nothing."""
    policy = DslPolicy(max_steps=5000)
    with pytest.raises(DslLimitError):
        await run_dsl(f") {LOOP} (", policy)
    with pytest.raises(DslLimitError):
        await run_dsl(f"(__txwtf_limits__) {LOOP}", policy)


@pytest.mark.parametrize(
    "src",
    [
        f"(spawn (lambda () {LOOP}))",
        f'(spawn "{LOOP}")',
        f'(spawn-isolated "{LOOP}")',
        "(fork)",
        "(kill 1)",
        '(msg-send "jobs" 1)',
        '(msg-recv "jobs")',
        '(with-lock "k" 1)',
        '(state-set "state_exec.defaults.limits.max_alloc_bytes" "99999999999")',
        '(state-set-tree "a" 1)',
        '(state-delete "__system")',
        '(state-watch "a")',
        "(set-priority 1 0)",
        "(ps)",
        # The same, reached indirectly.
        f'(eval (list (quote spawn) "{LOOP}"))',
        f'(apply spawn (list "{LOOP}"))',
    ],
)
async def test_a_program_is_one_process_with_no_reach(src):
    """The limits hold because nothing escapes them: no child process, message,
    lock or tree write. Each is refused with a PermissionError, which the program
    could catch, and none of them ran."""
    policy = DslPolicy(max_steps=100_000, max_wall_time=5.0)
    with pytest.raises(PermissionError, match="not available to TX.WTF programs"):
        await run_dsl(src, policy)


def test_every_intrinsic_but_the_listed_ones_is_refused():
    refused = set(refused_intrinsics())
    expected = {"spawn", "spawn-isolated", "fork", "msg-send", "state-set", "with-lock"}
    assert expected <= refused
    assert not refused & RUN_INTRINSICS
    assert "sleep" in refused  # replaced by run_dsl's own, below


async def test_wall_time_bounds_a_sleeping_program():
    policy = DslPolicy(max_wall_time=0.5)
    start = time.monotonic()
    with pytest.raises(DslLimitError) as e:
        await run_dsl("(while true (sleep 29))", policy)
    assert e.value.limit == "wall_time_exceeded"
    assert time.monotonic() - start < 5
    # Catching it doesn't help: the program ends at its next step.
    src = "(while true (try (sleep 29) (catch (PythonError e) nil)))"
    start = time.monotonic()
    with pytest.raises(DslLimitError) as e:
        await run_dsl(src, DslPolicy(max_wall_time=0.2))
    assert e.value.limit == "wall_time_exceeded"
    assert time.monotonic() - start < 5
    assert await run_dsl("(sleep 0.01) 5") == "5"


async def test_wall_time_bounds_a_native_call():
    async def slow():
        await asyncio.sleep(30)

    with pytest.raises(DslLimitError) as e:
        await run_dsl("(slow)", DslPolicy(max_wall_time=0.3), natives={"slow": slow})
    assert e.value.limit == "wall_time_exceeded"


async def test_a_slow_native_times_out():
    async def slow():
        await asyncio.sleep(30)

    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        await run_dsl("(slow)", DslPolicy(native_timeout=0.2), natives={"slow": slow})


async def test_natives_run_a_few_at_a_time():
    """The -async forms can start many calls; at most native_concurrency run."""
    running = peak = 0

    async def work(n):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        return n

    calls = " ".join(f"(work-async {i})" for i in range(10))
    src = f"(length (await-all (list {calls})))"
    out = await run_dsl(src, DslPolicy(native_concurrency=2), natives={"work": work})
    assert out == "10"
    assert peak == 2


async def test_print_goes_to_output_within_its_limit():
    out = []
    assert await run_dsl('(print "a" 1 (list 2)) 7', output=out) == "7"
    assert out == ["a 1 (2)"]
    with pytest.raises(DslLimitError) as e:
        await run_dsl('(while true (print "xxxxxxxxxx"))', DslPolicy(max_output=1000))
    assert e.value.limit == "output_limit_exceeded"
    src = '(while true (try (print "xxxxxxxxxx") (catch (PythonError e) nil)))'
    with pytest.raises(DslLimitError) as e:
        await run_dsl(src, DslPolicy(max_output=1000))
    assert e.value.limit == "output_limit_exceeded"


async def test_a_long_program_is_refused():
    with pytest.raises(DslError, match="longer than 100 bytes"):
        await run_dsl("(+ 1 2)" * 20, DslPolicy(max_source=100))


def test_policy_limits_must_be_positive():
    for bad in (
        {"max_steps": 0},
        {"max_time": -1.0},
        {"max_memory": 0},
        {"max_wall_time": 0},
        {"native_concurrency": 0},
        {"max_source": 0},
    ):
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
