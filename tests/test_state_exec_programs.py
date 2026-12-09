"""
txwtf.cfos's test programs, run through libcvc's state_exec (its C++ port) with
txwtf.cvc.run_dsl, under the default limits (docs/roadmap/LIBCVC_INTEGRATION.md, LC1).

tests/data/cfos_programs.json holds every program the cfos test suites
(tests/test_cfos_script.py and tests/test_cfos_scheduler.py, removed with cfos)
evaluated to plain data: 448 programs, each with the result cfos gave and the test
it came from. They run unchanged, and each must give cfos's result.

The cfos programs that didn't port are below, in their state_exec form, with why.
Of the rest: 44 failed under both evaluators (they needed names a test bound from
Python, or they tested a timeout), and 16 handed a closure or a class back to
Python, which run_dsl doesn't do (it returns the printed result).
"""

import json
import math
from pathlib import Path

import pytest

from txwtf.cvc import run_dsl

PROGRAMS = json.loads(
    (Path(__file__).parent / "data" / "cfos_programs.json").read_text()
)


def _same(got, want) -> bool:
    """cfos's result and state_exec's, compared as data: nil and () are both the
    empty list, and floats compare closely."""
    if want is None or want == []:
        return got is None or got == []
    if isinstance(want, bool) or isinstance(got, bool):
        return got is want
    if isinstance(want, float) or isinstance(got, float):
        return isinstance(got, (int, float)) and math.isclose(got, want, rel_tol=1e-9)
    if isinstance(want, list):
        return (
            isinstance(got, list)
            and len(got) == len(want)
            and all(_same(g, w) for g, w in zip(got, want))
        )
    if isinstance(want, dict):
        return (
            isinstance(got, dict)
            and got.keys() == want.keys()
            and all(_same(got[k], want[k]) for k in want)
        )
    return got == want


async def _value(src: str):
    return json.loads(await run_dsl(f"(json-encode (begin {src}\n))"))


def test_the_corpus_is_whole():
    assert len(PROGRAMS) == 448
    assert len({p["src"] for p in PROGRAMS}) == len(PROGRAMS)


@pytest.mark.parametrize(
    "program", PROGRAMS, ids=[f"{p['from']}#{i}" for i, p in enumerate(PROGRAMS)]
)
async def test_cfos_program_gives_cfos_result(program):
    got = await _value(program["src"])
    assert _same(got, program["expected"]), (program["src"], got)


# -- The ones that changed ------------------------------------------------------------


async def test_super_names_its_method_with_a_symbol():
    """cfos: (super self "add" ...), a string. state_exec takes the method's symbol,
    as (send obj "add" ...) still takes a string (test_evaluate_inheritance_*)."""
    src = """(begin
      (defclass Base
        (init (self initial) (set-attr self "balance" initial))
        (add (self amount)
          (set-attr self "balance" (+ (get-attr self "balance") amount))))
      (defclass Child (Base)
        (add (self amount) (super self add (* amount 0.5))))
      (set inst (Child 100))
      (send inst "add" 100)
      (get-attr inst "balance"))"""
    assert await _value(src) == 150.0
    src = """(begin
      (defclass Base (init (self) (set-attr self "base" "set")))
      (defclass Child (Base) (init (self) (super self init) (set-attr self "child" "set")))
      (set inst (Child))
      (list (get-attr inst "base") (get-attr inst "child")))"""
    assert await _value(src) == ["set", "set"]


async def test_a_macro_call_evaluates_its_expansion():
    """cfos returned a macro's expansion as code, for (eval ...) later
    (test_macro_stored_code_evaluated_later). state_exec evaluates it where the
    macro is called, so a free name must be bound by then; code kept for later is
    quoted instead."""
    assert (
        await _value("(defmacro make-adder (n) (+ x n)) (set x 10) (make-adder 5)")
        == 15
    )
    src = "(set add-5-code (quote (+ x 5))) (set x 10) (eval add-5-code)"
    assert await _value(src) == 15


async def test_root_sees_the_limits_call_first():
    """run_dsl applies its limits with a call before the program, in the same form
    (pycvc's Exec takes no limits of its own yet), so (root) is
    (begin (__txwtf_limits__) <the program's forms>...) and the program's first form
    is (nth (root) 2) (test_sync_live_code_modification and the other (root) tests
    counted from 0)."""
    src = "(begin (set r (nth (root) 2)) (set-nth r 3 42) (eval (nth r 3)))"
    assert await run_dsl(src) == "42"
    assert await run_dsl("(nth (root) 1)") == "(__txwtf_limits__)"
