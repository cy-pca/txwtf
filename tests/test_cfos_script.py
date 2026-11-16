import pytest
import threading
import time
import asyncio
from txwtf.cfos.script import (
    CFOSScriptEvaluator,
    AsyncCFOSScriptEvaluator,
    Symbol,
    ReturnException,
    EvaluationInterrupted,
    EvaluationTimeout,
    EvaluationNotComplete,
    StacklessCFOSScriptEvaluator,
    AsyncStacklessCFOSScriptEvaluator,
    EvaluatorState,
    EvalFrame,
    Closure,
    EvaluationStats,
)


# Test Parsing with sexpdata (updated to use evaluator)
def test_parse_sexp_basic():
    evaluator = CFOSScriptEvaluator()
    script = '(add-liquidity "pool1" 100)'
    expected = [Symbol("add-liquidity"), "pool1", 100]
    assert evaluator.parse(script) == expected


def test_parse_sexp_nested():
    evaluator = CFOSScriptEvaluator()
    script = '(add-liquidity (fetch-pool "ETH-USD") 50)'
    expected = [Symbol("add-liquidity"), [Symbol("fetch-pool"), "ETH-USD"], 50]
    assert evaluator.parse(script) == expected


def test_parse_sexp_with_numbers_and_floats():
    evaluator = CFOSScriptEvaluator()
    script = '(route-exchange "BTC" "ETH" 10.5)'
    expected = [Symbol("route-exchange"), "BTC", "ETH", 10.5]
    assert evaluator.parse(script) == expected


def test_parse_sexp_with_booleans():
    evaluator = CFOSScriptEvaluator()
    script = "(if-market-volatile t (combine 1 2) nil)"
    parsed = evaluator.parse(script)
    assert parsed == [
        Symbol("if-market-volatile"),
        Symbol("t"),
        [Symbol("combine"), 1, 2],
        Symbol("nil"),
    ]


def test_parse_sexp_quoted_strings():
    evaluator = CFOSScriptEvaluator()
    script = '(fetch-pool "ETH-USD with spaces")'
    expected = [Symbol("fetch-pool"), "ETH-USD with spaces"]
    assert evaluator.parse(script) == expected


def test_parse_sexp_invalid():
    evaluator = CFOSScriptEvaluator()
    script = "(unbalanced"
    with pytest.raises(ValueError):
        evaluator.parse(script)


# Test Restricted Built-ins (updated to use evaluator)
def test_built_in_restricted_safe():
    evaluator = CFOSScriptEvaluator()
    assert evaluator.built_in_callbacks["+"](1, 2, 3) == 6
    assert evaluator.built_in_callbacks["str-concat"]("a", "b") == "ab"
    obj = evaluator.built_in_callbacks["dict"]()
    evaluator.built_in_callbacks["set-attr"](obj, "key", 42)
    assert evaluator.built_in_callbacks["get-attr"](obj, "key") == 42


def test_built_in_list_operations():
    """Test list index operations: nth, set-nth, length, append, slice."""
    evaluator = CFOSScriptEvaluator()

    # Test nth (get by index)
    result = evaluator.evaluate(evaluator.parse("(nth (list 10 20 30) 1)"))
    assert result == 20

    # Test set-nth (set by index)
    result = evaluator.evaluate(
        evaluator.parse("(begin (set lst (list 1 2 3)) (set-nth lst 1 99) lst)")
    )
    assert result == [1, 99, 3]

    # Test length
    result = evaluator.evaluate(evaluator.parse("(length (list 1 2 3 4 5))"))
    assert result == 5

    # Test append
    result = evaluator.evaluate(
        evaluator.parse("(begin (set lst (list 1 2)) (append lst 3) lst)")
    )
    assert result == [1, 2, 3]

    # Test slice with start only
    result = evaluator.evaluate(evaluator.parse("(slice (list 0 1 2 3 4) 2)"))
    assert result == [2, 3, 4]

    # Test slice with start and end
    result = evaluator.evaluate(evaluator.parse("(slice (list 0 1 2 3 4) 1 3)"))
    assert result == [1, 2]

    # Test del-nth (delete by index)
    result = evaluator.evaluate(
        evaluator.parse("(begin (set lst (list 10 20 30)) (del-nth lst 1))")
    )
    assert result == 20  # Returns deleted value
    result = evaluator.evaluate(
        evaluator.parse("(begin (set lst (list 10 20 30)) (del-nth lst 1) lst)")
    )
    assert result == [10, 30]  # List is modified


def test_built_in_dict_delete():
    """Test dictionary delete operations: del-attr."""
    evaluator = CFOSScriptEvaluator()

    # Test del-attr (delete by key)
    result = evaluator.evaluate(
        evaluator.parse('(begin (set d (dict "a" 1 "b" 2)) (del-attr d "a"))')
    )
    assert result == 1  # Returns deleted value
    result = evaluator.evaluate(
        evaluator.parse('(begin (set d (dict "a" 1 "b" 2)) (del-attr d "a") d)')
    )
    assert result == {"b": 2}  # Dict is modified


# Test Evaluation Basics (updated to use evaluator)
def test_evaluate_simple_defun_call():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse(
        '(begin (defun greet (name) (str-concat "Hello, " name)) (greet "World"))'
    )
    result = evaluator.evaluate(expr)
    assert result == "Hello, World"


def test_evaluate_nested_function_call():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse(
        "(begin (defun add (a b) (+ a b)) (defun mul (a b) (* a b)) (add (mul 2 3) 4))"
    )
    result = evaluator.evaluate(expr)
    assert result == 10


# Test Special Forms (updated to use evaluator)
def test_evaluate_if_true():
    evaluator = CFOSScriptEvaluator()
    expr = [Symbol("if"), 1, 42, 0]
    result = evaluator.evaluate(expr)
    assert result == 42


def test_evaluate_if_false():
    evaluator = CFOSScriptEvaluator()
    expr = [Symbol("if"), 0, 42, 99]
    result = evaluator.evaluate(expr)
    assert result == 99


def test_evaluate_begin():
    evaluator = CFOSScriptEvaluator()
    expr = [Symbol("begin"), 1, 2, 3]
    result = evaluator.evaluate(expr)
    assert result == 3


def test_evaluate_while():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse("(begin (set i 0) (while (< i 5) (set i (+ i 1))) i)")
    env = {}
    result = evaluator.evaluate(expr, env)
    assert env["i"] == 5
    assert result == 5  # Last in begin


def test_evaluate_for():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse(
        "(begin (set sum 0) (for x (list 1 2 3) (set sum (+ sum x))) sum)"
    )
    env = {}
    result = evaluator.evaluate(expr, env)
    assert env["sum"] == 6


def test_evaluate_lambda_fixed_multi_body():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse("(lambda (a b) (set temp (+ a b)) temp)")
    func = evaluator.evaluate(expr)
    assert func(3, 4) == 7


def test_evaluate_lambda_variadic():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse("(lambda (&rest args) (+ args))")
    func = evaluator.evaluate(expr)
    assert func(1, 2, 3) == 6


def test_evaluate_return():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse("(lambda () (return 42) 0)")
    func = evaluator.evaluate(expr)
    assert func() == 42


def test_evaluate_let():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse("(let ((x 10) (y 20)) (+ x y))")
    result = evaluator.evaluate(expr)
    assert result == 30


# Test User-Defined Macros via defmacro
def test_evaluate_user_macro_if_true():
    evaluator = CFOSScriptEvaluator()
    script = """
    (defmacro my-if (cond then-expr else-expr)
        (if cond then-expr else-expr))
    (set x 10)
    (eval (my-if (> x 5) "big" "small"))
    """
    result = evaluator.evaluate(evaluator.parse(script))
    assert result == "big"


def test_evaluate_user_macro_if_false():
    evaluator = CFOSScriptEvaluator()
    script = """
    (defmacro my-if (cond then-expr else-expr)
        (if cond then-expr else-expr))
    (set x 3)
    (eval (my-if (> x 5) "big" "small"))
    """
    result = evaluator.evaluate(evaluator.parse(script))
    assert result == "small"


def test_evaluate_user_macro_template():
    evaluator = CFOSScriptEvaluator()
    script = """
    (defmacro make-multiplier (factor)
        (* x factor))
    (set x 10)
    (eval (make-multiplier 5))
    """
    result = evaluator.evaluate(evaluator.parse(script))
    assert result == 50


# Test Named Functions (updated to use evaluator)
def test_evaluate_defun_and_call():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse("(begin (defun double (x) (* x 2)) (double 21))")
    result = evaluator.evaluate(expr)
    assert result == 42.0


def test_evaluate_return_named_func_to_python():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse("(defun add-fee (amount) (* amount 1.05))")
    env = {}
    evaluator.evaluate(expr, env)
    py_func = env["add-fee"]
    assert py_func(100) == 105.0


# Test OO Features (updated to use evaluator)
def test_evaluate_defclass_default_init():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse("(defclass SimpleClass )")
    env = {}
    evaluator.evaluate(expr, env)
    simple_class = env["SimpleClass"]
    inst = simple_class()
    assert isinstance(inst, dict)
    assert "finalize" in inst["__class__"]


def test_evaluate_defclass_user_init_and_method():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse(
        '(begin (defclass TestClass (init (self val) (set-attr self "val" val)) (finalize (self) "Finalized") (getVal (self) (get-attr self "val"))) (set inst (TestClass 42)) (send inst "getVal"))'
    )
    result = evaluator.evaluate(expr)
    assert result == 42


def test_evaluate_return_class_to_python():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse(
        '(defclass PyClass (init (self initial) (set-attr self "balance" initial)) (add (self amount) (set-attr self "balance" (+ (get-attr self "balance") amount))))'
    )
    env = {}
    evaluator.evaluate(expr, env)
    py_class = evaluator.wrap_to_py(env["PyClass"])
    py_inst = py_class(100)
    assert py_inst.balance == 100
    py_inst.add(50)
    assert py_inst.balance == 150
    assert py_inst.finalize() is None  # Default finalize does nothing


def test_evaluate_inheritance_base_and_child():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse(
        '(begin (defclass Base (init (self initial) (set-attr self "balance" initial)) (add (self amount) (set-attr self "balance" (+ (get-attr self "balance") amount)))) (defclass Child (Base) (add (self amount) (super self "add" (* amount 0.5)))) (set inst (Child 100)) (send inst "add" 100) (get-attr inst "balance"))'
    )
    result = evaluator.evaluate(expr)
    assert result == 150.0  # 100 + 100*0.5


def test_evaluate_inheritance_init_chain():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse(
        '(begin (defclass Base (init (self) (set-attr self "base" "set"))) (defclass Child (Base) (init (self) (super self "init") (set-attr self "child" "set"))) (set inst (Child)) (list (get-attr inst "base") (get-attr inst "child")))'
    )
    result = evaluator.evaluate(expr)
    assert result == ["set", "set"]


def test_evaluate_return_inherited_class_to_python():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse(
        '(begin (defclass Base (method (self) 10)) (defclass Child (Base) (method (self) (+ (super self "method") 20))))'
    )
    env = {}
    evaluator.evaluate(expr, env)
    child_class = evaluator.wrap_to_py(env["Child"])
    child_inst = child_class()
    assert child_inst.method() == 30


def test_evaluate_return_instance_to_python():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse(
        '(begin (defclass InstClass (init (self val) (set-attr self "val" val)) (getVal (self) (get-attr self "val"))) (InstClass 99))'
    )
    dsl_inst = evaluator.evaluate(expr)
    py_inst = evaluator.wrap_to_py(dsl_inst)
    assert py_inst.val == 99
    assert py_inst.getVal() == 99


# Test Scoping and Closures (New)
def test_scoping_local_set_not_affect_outer():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse(
        "(begin (set x 10) (let ((f (lambda () (set x 20)))) (f) x))"
    )
    result = evaluator.evaluate(expr)
    assert result == 10  # Local set in f doesn't affect global x


def test_scoping_read_global():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse("(begin (set x 10) (let ((f (lambda () x))) (f)))")
    result = evaluator.evaluate(expr)
    assert result == 10  # f reads global x


def test_scoping_closure_capture_outer():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse("(begin (let ((outer 42)) (set f (lambda () outer)) (f)))")
    result = evaluator.evaluate(expr)
    assert result == 42  # f captures outer from defining scope


def test_scoping_nested_closure():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse(
        "(begin (let ((outer 100)) (set g (lambda (mid) (let ((inner mid)) (lambda () (+ outer inner))))) (set h (g 50)) (h)))"
    )
    result = evaluator.evaluate(expr)
    assert result == 150  # Nested lambda captures outer and mid


def test_scoping_local_shadow_global():
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse(
        "(begin (set x 10) (let ((f (lambda () (set x 20) x))) (let ((res (f))) (list res x))))"
    )
    result = evaluator.evaluate(expr)
    assert result == [20, 10]  # Local shadow in f, global unchanged


# Test Env-Bound Python Objects/Functions (New)
def test_env_bound_python_function_call():
    def py_double(n):
        return n * 2

    env = {"py_double": py_double}
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse("(py_double 21)")
    result = evaluator.evaluate(expr, env)
    assert result == 42  # Calls Python function from env


def test_env_bound_python_class_instantiation_and_access():
    class PyTestClass:
        def __init__(self, val):
            self.val = val

        def getVal(self):
            return self.val

    env = {"PyTestClass": PyTestClass}
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse('(begin (set inst (PyTestClass 42)) (get-attr inst "val"))')
    result = evaluator.evaluate(expr, env)
    assert result == 42  # Instantiates Python class, accesses attr


def test_env_bound_python_instance_access():
    class PyInstClass:
        def __init__(self, val):
            self.val = val

        def getVal(self):
            return self.val

    py_inst = PyInstClass(99)
    env = {"py_inst": py_inst}
    evaluator = CFOSScriptEvaluator()
    expr = evaluator.parse('(get-attr py_inst "val")')
    result = evaluator.evaluate(expr, env)
    assert result == 99  # Accesses Python instance attr

    expr = evaluator.parse('(send py_inst "getVal")')
    result = evaluator.evaluate(expr, env)
    assert result == 99  # Calls Python instance method with send


# Test Error Handling (unchanged)
def test_evaluate_unknown_variable():
    evaluator = CFOSScriptEvaluator()
    expr = Symbol("unknown")
    with pytest.raises(NameError):
        evaluator.evaluate(expr)


def test_evaluate_defun_arg_mismatch():
    evaluator = CFOSScriptEvaluator()
    script = "(begin (defun add (a b) (+ a b)) (add 1))"
    with pytest.raises(TypeError):
        evaluator.evaluate(evaluator.parse(script))


def test_evaluate_invalid_send():
    obj = {}
    evaluator = CFOSScriptEvaluator()
    with pytest.raises(KeyError):
        evaluator.built_in_callbacks["send"](obj, "nonexistent")


# Integration Test
def test_full_script_with_defmacro():
    evaluator = CFOSScriptEvaluator()
    script = """
    (defmacro when (cond body)
        (if cond body nil))
    (set result 0)
    (set x 10)
    (eval (when (> x 5) (set result (+ x 100))))
    result
    """
    parsed = evaluator.parse(script)
    result = evaluator.evaluate(parsed)
    assert result == 110


def test_defmacro_simple():
    """Test simple macro definition and expansion with eval."""
    evaluator = CFOSScriptEvaluator()
    script = """
    (defmacro when (cond body)
        (if cond body nil))
    
    (set x 10)
    (eval (when (> x 5) (+ x 100)))
    """
    parsed = evaluator.parse(script)
    result = evaluator.evaluate(parsed)
    assert result == 110


def test_defmacro_returns_unevaluated_code():
    """Test that macro returns code structure without evaluating."""
    evaluator = CFOSScriptEvaluator()
    script = """
    (defmacro add-one (x)
        (+ x 1))
    
    (add-one 5)
    """
    parsed = evaluator.parse(script)
    result = evaluator.evaluate(parsed)
    # Should return the substituted code, not the evaluated result
    assert result == [Symbol("+"), 5, 1]


def test_defmacro_with_eval():
    """Test macro expansion followed by explicit eval."""
    evaluator = CFOSScriptEvaluator()
    script = """
    (defmacro double-it (expr)
        (begin expr expr))
    
    (set counter 0)
    (eval (double-it (set counter (+ counter 1))))
    counter
    """
    parsed = evaluator.parse(script)
    result = evaluator.evaluate(parsed)
    assert result == 2


def test_defmacro_unless():
    """Test unless macro (opposite of when)."""
    evaluator = CFOSScriptEvaluator()
    script = """
    (defmacro unless (cond body)
        (if cond nil body))
    
    (set x 3)
    (eval (unless (> x 5) "x is small"))
    """
    parsed = evaluator.parse(script)
    result = evaluator.evaluate(parsed)
    assert result == "x is small"


def test_defmacro_substitution():
    """Test that macros perform syntactic substitution."""
    evaluator = CFOSScriptEvaluator()
    script = """
    (defmacro swap (a b)
        (begin
            (set temp a)
            (set a b)
            (set b temp)))
    
    (set x 1)
    (set y 2)
    (eval (swap x y))
    (list x y)
    """
    parsed = evaluator.parse(script)
    result = evaluator.evaluate(parsed)
    assert result == [2, 1]


def test_eval_with_quote():
    """Test eval with quoted expressions for delayed evaluation."""
    evaluator = CFOSScriptEvaluator()
    script = """
    (set code (quote (+ 1 2 3)))
    (eval code)
    """
    parsed = evaluator.parse(script)
    result = evaluator.evaluate(parsed)
    assert result == 6


def test_eval_builds_and_executes_code():
    """Test building code dynamically and evaluating it."""
    evaluator = CFOSScriptEvaluator()
    script = """
    (set op (quote +))
    (set code (list op 10 20 30))
    (eval code)
    """
    parsed = evaluator.parse(script)
    result = evaluator.evaluate(parsed)
    assert result == 60


def test_macro_stored_code_evaluated_later():
    """Test storing macro result and evaluating it later."""
    evaluator = CFOSScriptEvaluator()
    script = """
    (defmacro make-adder (n)
        (+ x n))
    
    (set add-5-code (make-adder 5))
    (set x 10)
    (eval add-5-code)
    """
    parsed = evaluator.parse(script)
    result = evaluator.evaluate(parsed)
    assert result == 15


# =====================
# Async Evaluator Tests
# =====================


@pytest.mark.asyncio
async def test_async_evaluator_basic():
    """Test basic async evaluation."""
    evaluator = AsyncCFOSScriptEvaluator()
    result = await evaluator.evaluate_script("(+ 1 2 3)")
    assert result == 6


@pytest.mark.asyncio
async def test_async_evaluator_defun():
    """Test async defun and function calls."""
    evaluator = AsyncCFOSScriptEvaluator()
    script = """
    (begin
        (defun add (a b) (+ a b))
        (add 10 20))
    """
    result = await evaluator.evaluate_script(script)
    assert result == 30


@pytest.mark.asyncio
async def test_async_evaluator_control_flow():
    """Test async control flow (if, while, for)."""
    evaluator = AsyncCFOSScriptEvaluator()

    # Test if
    result = await evaluator.evaluate_script("(if (> 5 3) 100 200)")
    assert result == 100

    # Test while
    result = await evaluator.evaluate_script("""
        (begin
            (set x 0)
            (set sum 0)
            (while (< x 5)
                (begin
                    (set sum (+ sum x))
                    (set x (+ x 1))))
            sum)
    """)
    assert result == 10  # 0+1+2+3+4

    # Test for
    result = await evaluator.evaluate_script("""
        (begin
            (set sum 0)
            (for i (list 1 2 3 4)
                (set sum (+ sum i)))
            sum)
    """)
    assert result == 10


@pytest.mark.asyncio
async def test_async_evaluator_lambda():
    """Test async lambda and closures."""
    evaluator = AsyncCFOSScriptEvaluator()
    script = """
    (begin
        (set make-adder (lambda (n) (lambda (x) (+ x n))))
        (set add-5 (make-adder 5))
        (add-5 10))
    """
    result = await evaluator.evaluate_script(script)
    assert result == 15


@pytest.mark.asyncio
async def test_async_evaluator_defclass():
    """Test async class definitions."""
    evaluator = AsyncCFOSScriptEvaluator()
    script = """
    (begin
        (defclass Counter
            (init (self start)
                (set-attr self "count" start))
            (incr (self)
                (set-attr self "count" (+ (get-attr self "count") 1)))
            (get-count (self)
                (get-attr self "count")))
        (set c (Counter 10))
        (send c "incr")
        (send c "incr")
        (send c "get-count"))
    """
    result = await evaluator.evaluate_script(script)
    assert result == 12


@pytest.mark.asyncio
async def test_async_evaluator_macros():
    """Test async macro expansion."""
    evaluator = AsyncCFOSScriptEvaluator()
    script = """
    (begin
        (defmacro when (cond body)
            (if cond body nil))
        (set x 10)
        (eval (when (> x 5) 100)))
    """
    result = await evaluator.evaluate_script(script)
    assert result == 100


@pytest.mark.asyncio
async def test_async_evaluator_with_async_callbacks():
    """Test async evaluator with custom async callbacks."""
    import asyncio

    async def async_fetch(url):
        """Simulated async fetch."""
        await asyncio.sleep(0.01)  # Simulate I/O
        return f"fetched:{url}"

    async def async_delay(seconds, value):
        """Simulated async delay."""
        await asyncio.sleep(seconds)
        return value

    evaluator = AsyncCFOSScriptEvaluator(
        async_callbacks={
            "fetch": async_fetch,
            "delay": async_delay,
        }
    )

    # Test async fetch
    result = await evaluator.evaluate_script('(fetch "http://example.com")')
    assert result == "fetched:http://example.com"

    # Test async delay
    result = await evaluator.evaluate_script("(delay 0.01 42)")
    assert result == 42


@pytest.mark.asyncio
async def test_async_evaluator_concurrent_execution():
    """Test running multiple scripts concurrently."""
    import asyncio

    evaluator = AsyncCFOSScriptEvaluator()

    # Run multiple evaluations concurrently
    results = await asyncio.gather(
        evaluator.evaluate_script("(+ 1 2)"),
        evaluator.evaluate_script("(* 3 4)"),
        evaluator.evaluate_script("(+ 10 5)"),
    )

    assert results == [3, 12, 15]


@pytest.mark.asyncio
async def test_async_evaluator_list_operations():
    """Test list operations in async evaluator."""
    evaluator = AsyncCFOSScriptEvaluator()

    # Test nth
    result = await evaluator.evaluate_script("(nth (list 10 20 30) 1)")
    assert result == 20

    # Test length
    result = await evaluator.evaluate_script("(length (list 1 2 3 4 5))")
    assert result == 5

    # Test del-nth
    result = await evaluator.evaluate_script(
        "(begin (set lst (list 10 20 30)) (del-nth lst 1) lst)"
    )
    assert result == [10, 30]


@pytest.mark.asyncio
async def test_async_evaluator_wrap_to_py():
    """Test wrap_to_py in async evaluator."""
    evaluator = AsyncCFOSScriptEvaluator()

    # Define a class with Python-friendly method names (no hyphens)
    env = {}
    await evaluator.evaluate_script(
        """
        (defclass Counter
            (init (self start)
                (set-attr self "count" start))
            (incr (self)
                (set-attr self "count" (+ (get-attr self "count") 1)))
            (getcount (self)
                (get-attr self "count")))
    """,
        env,
    )

    # Wrap the class constructor
    Counter = evaluator.wrap_to_py(env["Counter"])

    # Create instance via async constructor
    inst = await Counter(10)

    # Call methods (they're async in the wrapped version)
    await inst.incr()
    await inst.incr()
    count = await inst.getcount()
    assert count == 12

    # Direct attribute access still works
    assert inst.count == 12

    # Setting attributes works
    inst.count = 100
    assert inst.count == 100


# ================================
# Interrupt and Timeout Tests
# ================================


def test_sync_evaluator_interrupt():
    """Test that sync evaluator can be interrupted from another thread."""
    evaluator = CFOSScriptEvaluator()

    # Script with infinite loop
    script = "(begin (set x 0) (while t (set x (+ x 1))))"
    expr = evaluator.parse(script)

    result = [None]
    exception = [None]

    def run_eval():
        try:
            result[0] = evaluator.evaluate(expr)
        except EvaluationInterrupted as e:
            exception[0] = e

    thread = threading.Thread(target=run_eval)
    thread.start()

    # Give it a moment to start, then interrupt
    time.sleep(0.05)
    evaluator.interrupt()

    thread.join(timeout=2.0)
    assert not thread.is_alive(), "Thread should have terminated"
    assert exception[0] is not None
    assert isinstance(exception[0], EvaluationInterrupted)

    # Reset for future use
    evaluator.reset_interrupt()


def test_sync_evaluator_timeout():
    """Test that sync evaluator times out on long-running scripts."""
    evaluator = CFOSScriptEvaluator()

    # Script with infinite loop
    script = "(begin (set x 0) (while t (set x (+ x 1))))"
    expr = evaluator.parse(script)

    with pytest.raises(EvaluationTimeout):
        evaluator.evaluate(expr, timeout=0.1)


def test_sync_evaluator_timeout_success():
    """Test that sync evaluator completes within timeout."""
    evaluator = CFOSScriptEvaluator()

    # Script that completes quickly
    script = "(+ 1 2 3)"
    expr = evaluator.parse(script)

    result = evaluator.evaluate(expr, timeout=5.0)
    assert result == 6


def test_sync_evaluator_reset_interrupt():
    """Test that reset_interrupt allows new evaluations."""
    evaluator = CFOSScriptEvaluator()

    # Interrupt without running
    evaluator.interrupt()

    # Should raise on next eval
    with pytest.raises(EvaluationInterrupted):
        evaluator.evaluate(evaluator.parse("(+ 1 2)"))

    # Reset and try again
    evaluator.reset_interrupt()
    result = evaluator.evaluate(evaluator.parse("(+ 1 2)"))
    assert result == 3


@pytest.mark.asyncio
async def test_async_evaluator_interrupt():
    """Test that async evaluator can be interrupted from another coroutine."""
    evaluator = AsyncCFOSScriptEvaluator()

    # Script with infinite loop
    script = "(begin (set x 0) (while t (set x (+ x 1))))"

    async def interrupt_after_delay():
        await asyncio.sleep(0.05)
        evaluator.interrupt()

    # Start both tasks
    interrupt_task = asyncio.create_task(interrupt_after_delay())

    with pytest.raises(EvaluationInterrupted):
        await evaluator.evaluate_script(script)

    await interrupt_task
    evaluator.reset_interrupt()


@pytest.mark.asyncio
async def test_async_evaluator_timeout():
    """Test that async evaluator times out on long-running scripts."""
    evaluator = AsyncCFOSScriptEvaluator()

    # Script with infinite loop
    script = "(begin (set x 0) (while t (set x (+ x 1))))"

    with pytest.raises(EvaluationTimeout):
        await evaluator.evaluate_script(script, timeout=0.1)


@pytest.mark.asyncio
async def test_async_evaluator_timeout_success():
    """Test that async evaluator completes within timeout."""
    evaluator = AsyncCFOSScriptEvaluator()

    result = await evaluator.evaluate_script("(+ 1 2 3)", timeout=5.0)
    assert result == 6


@pytest.mark.asyncio
async def test_async_evaluator_reset_interrupt():
    """Test that reset_interrupt allows new evaluations."""
    evaluator = AsyncCFOSScriptEvaluator()

    # Interrupt without running
    evaluator.interrupt()

    # Should raise on next eval
    with pytest.raises(EvaluationInterrupted):
        await evaluator.evaluate_script("(+ 1 2)")

    # Reset and try again
    evaluator.reset_interrupt()
    result = await evaluator.evaluate_script("(+ 1 2)")
    assert result == 3


@pytest.mark.asyncio
async def test_async_evaluator_interrupt_in_for_loop():
    """Test that interrupt works in for loops."""
    evaluator = AsyncCFOSScriptEvaluator()

    # Create a large list to iterate over
    script = """
    (begin
        (defun make-big-list (n)
            (begin
                (set result (list))
                (set i 0)
                (while (< i n)
                    (begin
                        (append result i)
                        (set i (+ i 1))))
                result))
        (set big-list (make-big-list 10000))
        (set sum 0)
        (for x big-list
            (set sum (+ sum x)))
        sum)
    """

    async def interrupt_after_delay():
        await asyncio.sleep(0.02)
        evaluator.interrupt()

    interrupt_task = asyncio.create_task(interrupt_after_delay())

    with pytest.raises(EvaluationInterrupted):
        await evaluator.evaluate_script(script)

    await interrupt_task
    evaluator.reset_interrupt()


# =============================================
# Root Special Form and Live Modification Tests
# =============================================


def test_sync_root_special_form_basic():
    """Test that root returns the original expression."""
    evaluator = CFOSScriptEvaluator()
    script = "(begin (set r (root)) r)"
    expr = evaluator.parse(script)
    result = evaluator.evaluate(expr)
    # Result should be the same expression we passed in
    assert result == expr


def test_sync_live_code_modification():
    """Test live modification of running code via root."""
    evaluator = CFOSScriptEvaluator()

    # Script that modifies its own code structure, then reads the modified value
    # We store the root as 'r', modify element at index 2 to be 42, then eval it
    script = "(begin (set r (root)) (set-nth r 3 42) (eval (nth r 3)))"
    expr = evaluator.parse(script)
    result = evaluator.evaluate(expr)

    # We modified r[3] (which was originally (eval (nth r 3))) to be 42
    # Then evaluated it, getting 42
    assert result == 42


def test_sync_live_modification_in_loop():
    """Test modifying executable code within a loop - changes loop body logic mid-execution."""
    evaluator = CFOSScriptEvaluator()

    # Script structure:
    # (begin
    #   (set counter 0)
    #   (set results (list))
    #   (while (< counter 3)
    #     (begin
    #       (append results counter)          ; <-- We will modify this line (index 4 in while body)
    #       (if (= counter 1)
    #         (set-nth (nth (nth (root) 3) 2) 1 (quote (append results (* counter 10)))))
    #       (set counter (+ counter 1))))
    #   results)
    #
    # On iteration 0: appends 0
    # On iteration 1: appends 1, THEN modifies the append line to multiply by 10
    # On iteration 2: appends 20 (because code was modified!)

    script = """
    (begin
        (set counter 0)
        (set results (list))
        (while (< counter 3)
            (begin
                (append results counter)
                (if (= counter 1)
                    (set-nth (nth (nth (root) 3) 2) 1 (quote (append results (* counter 10)))))
                (set counter (+ counter 1))))
        results)
    """
    expr = evaluator.parse(script)
    result = evaluator.evaluate(expr)

    # Iteration 0: appends 0 (original code)
    # Iteration 1: appends 1 (original code), then modifies to (* counter 10)
    # Iteration 2: appends 20 (modified code: 2 * 10 = 20)
    assert result == [0, 1, 20]


def test_sync_root_modification_affects_execution():
    """Test that modifying root affects subsequent execution."""
    evaluator = CFOSScriptEvaluator()

    # Script structure: (begin (set r (root)) (set-nth r 2 "modified") <placeholder>)
    # We'll modify element 2 to be a value, then element 3 will be evaluated
    # But since element 3 is the placeholder (0), we need a different approach
    # Let's use a script that checks the root to see if it was modified
    script = "(begin (set r (root)) (set-nth r 3 100) (nth r 3))"
    expr = evaluator.parse(script)
    result = evaluator.evaluate(expr)

    # r[3] was originally (nth r 3), we replaced it with 100, and then
    # (nth r 3) returns 100
    assert result == 100


@pytest.mark.asyncio
async def test_async_root_special_form_basic():
    """Test that async root returns the original expression."""
    evaluator = AsyncCFOSScriptEvaluator()
    script = "(begin (set r (root)) r)"
    expr = evaluator.parse(script)
    result = await evaluator.evaluate(expr)
    assert result == expr


@pytest.mark.asyncio
async def test_async_live_code_modification():
    """Test live modification of running code via root in async evaluator."""
    evaluator = AsyncCFOSScriptEvaluator()

    # Same as sync version - modify root and read modified value
    script = "(begin (set r (root)) (set-nth r 3 42) (eval (nth r 3)))"
    expr = evaluator.parse(script)
    result = await evaluator.evaluate(expr)
    assert result == 42


@pytest.mark.asyncio
async def test_async_live_modification_in_loop():
    """Test modifying executable code within a loop in async evaluator."""
    evaluator = AsyncCFOSScriptEvaluator()

    # Same as sync version: modify the loop body mid-execution
    # On iteration 0: appends 0
    # On iteration 1: appends 1, THEN modifies the append line to multiply by 10
    # On iteration 2: appends 20 (because code was modified!)

    script = """
    (begin
        (set counter 0)
        (set results (list))
        (while (< counter 3)
            (begin
                (append results counter)
                (if (= counter 1)
                    (set-nth (nth (nth (root) 3) 2) 1 (quote (append results (* counter 10)))))
                (set counter (+ counter 1))))
        results)
    """
    expr = evaluator.parse(script)
    result = await evaluator.evaluate(expr)

    assert result == [0, 1, 20]


# ================================
# Pause/Resume Tests
# ================================


def test_sync_pause_resume():
    """Test that sync evaluator can be paused and resumed."""
    evaluator = CFOSScriptEvaluator()

    # Script that counts up
    script = "(begin (set x 0) (while (< x 100) (set x (+ x 1))) x)"
    expr = evaluator.parse(script)

    result = [None]
    x_values = []

    def run_eval():
        try:
            result[0] = evaluator.evaluate(expr)
        except Exception as e:
            result[0] = e

    thread = threading.Thread(target=run_eval)
    thread.start()

    # Pause, wait, resume cycle
    time.sleep(0.01)
    evaluator.pause()
    assert evaluator.is_paused()

    # Give it a moment - the eval should be blocked
    time.sleep(0.02)

    # Resume
    evaluator.resume()
    assert not evaluator.is_paused()

    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert result[0] == 100


def test_sync_pause_interrupt_while_paused():
    """Test that interrupt works even while paused."""
    evaluator = CFOSScriptEvaluator()

    script = "(while t (set x 1))"
    expr = evaluator.parse(script)

    exception = [None]

    def run_eval():
        try:
            evaluator.evaluate(expr)
        except EvaluationInterrupted as e:
            exception[0] = e

    thread = threading.Thread(target=run_eval)
    thread.start()

    time.sleep(0.01)
    evaluator.pause()
    time.sleep(0.01)

    # Interrupt while paused
    evaluator.interrupt()
    evaluator.resume()  # Need to resume so the check can happen

    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert isinstance(exception[0], EvaluationInterrupted)

    evaluator.reset_interrupt()


@pytest.mark.asyncio
async def test_async_pause_resume():
    """Test that async evaluator can be paused and resumed."""
    evaluator = AsyncCFOSScriptEvaluator()

    script = "(begin (set x 0) (while (< x 100) (set x (+ x 1))) x)"

    result = [None]

    async def run_eval():
        result[0] = await evaluator.evaluate_script(script)

    eval_task = asyncio.create_task(run_eval())

    # Let it run a bit
    await asyncio.sleep(0.01)

    # Pause
    evaluator.pause()
    assert evaluator.is_paused()

    await asyncio.sleep(0.02)

    # Resume
    evaluator.resume()
    assert not evaluator.is_paused()

    await eval_task
    assert result[0] == 100


@pytest.mark.asyncio
async def test_async_pause_interrupt_while_paused():
    """Test that interrupt works even while paused in async evaluator."""
    evaluator = AsyncCFOSScriptEvaluator()

    script = "(while t (set x 1))"

    async def run_and_interrupt():
        async def run_eval():
            try:
                await evaluator.evaluate_script(script)
            except EvaluationInterrupted:
                return "interrupted"
            return "completed"

        async def pause_and_interrupt():
            await asyncio.sleep(0.01)
            evaluator.pause()
            await asyncio.sleep(0.01)
            evaluator.interrupt()
            evaluator.resume()

        result, _ = await asyncio.gather(run_eval(), pause_and_interrupt())
        return result

    result = await run_and_interrupt()
    assert result == "interrupted"
    evaluator.reset_interrupt()


# ================================
# Stress Tests for Race Conditions
# ================================


def test_sync_stress_multiple_evaluators():
    """Stress test with many evaluator threads starting/stopping."""
    import random

    num_evaluators = 10
    iterations = 5
    evaluators = [CFOSScriptEvaluator() for _ in range(num_evaluators)]

    results = []
    errors = []

    def worker(evaluator, idx, iteration):
        try:
            # Random script that takes varying time
            script = f"(begin (set x 0) (while (< x {10 + random.randint(0, 20)}) (set x (+ x 1))) (+ x {idx}))"
            expr = evaluator.parse(script)
            result = evaluator.evaluate(expr, timeout=5.0)
            results.append((idx, iteration, result))
        except EvaluationTimeout:
            # Timeout is OK in stress test
            results.append((idx, iteration, "timeout"))
        except Exception as e:
            errors.append((idx, iteration, str(e)))

    for iteration in range(iterations):
        threads = []
        for idx, evaluator in enumerate(evaluators):
            t = threading.Thread(target=worker, args=(evaluator, idx, iteration))
            threads.append(t)
            t.start()

        # Random interrupts to some evaluators
        time.sleep(0.001)
        for i in range(0, num_evaluators, 3):
            evaluators[i].interrupt()

        time.sleep(0.002)

        # Reset all and let them complete
        for evaluator in evaluators:
            evaluator.reset_interrupt()

        for t in threads:
            t.join(timeout=5.0)

    # Should have no critical errors (interrupted is OK)
    critical_errors = [e for e in errors if "interrupted" not in str(e[2]).lower()]
    assert len(critical_errors) == 0, f"Critical errors: {critical_errors}"


def test_sync_stress_rapid_pause_resume():
    """Stress test with rapid pause/resume cycles."""
    evaluator = CFOSScriptEvaluator()

    script = "(begin (set x 0) (while (< x 1000) (set x (+ x 1))) x)"
    expr = evaluator.parse(script)

    result = [None]

    def run_eval():
        try:
            result[0] = evaluator.evaluate(expr)
        except Exception as e:
            result[0] = e

    thread = threading.Thread(target=run_eval)
    thread.start()

    # Rapidly pause/resume
    for _ in range(50):
        time.sleep(0.001)
        evaluator.pause()
        time.sleep(0.001)
        evaluator.resume()

    thread.join(timeout=5.0)
    assert not thread.is_alive(), "Thread should have completed"
    assert result[0] == 1000, f"Expected 1000, got {result[0]}"


def test_sync_stress_concurrent_interrupt_reset():
    """Test that concurrent interrupt/reset doesn't cause issues."""
    evaluator = CFOSScriptEvaluator()

    completed = [0]
    interrupted = [0]
    errors = []

    def run_short_script():
        try:
            script = "(+ 1 2 3)"
            result = evaluator.evaluate(evaluator.parse(script))
            if result == 6:
                completed[0] += 1
        except EvaluationInterrupted:
            interrupted[0] += 1
        except Exception as e:
            errors.append(e)

    def interrupt_reset_loop():
        for _ in range(100):
            evaluator.interrupt()
            time.sleep(0.0001)
            evaluator.reset_interrupt()
            time.sleep(0.0001)

    threads = []

    # Start interrupt/reset thread
    ir_thread = threading.Thread(target=interrupt_reset_loop)
    ir_thread.start()

    # Run many short scripts concurrently
    for _ in range(50):
        t = threading.Thread(target=run_short_script)
        threads.append(t)
        t.start()
        time.sleep(0.002)

    ir_thread.join()
    for t in threads:
        t.join(timeout=1.0)

    # Should have no errors other than interrupts
    assert len(errors) == 0, f"Errors: {errors}"
    # Some should have completed, some might have been interrupted
    assert completed[0] + interrupted[0] == 50


@pytest.mark.asyncio
async def test_async_stress_concurrent_evaluations():
    """Stress test with many concurrent async evaluations."""
    evaluator = AsyncCFOSScriptEvaluator()

    async def run_script(idx):
        script = f"(begin (set x 0) (while (< x 50) (set x (+ x 1))) (+ x {idx}))"
        return await evaluator.evaluate_script(script)

    # Run many concurrent evaluations
    tasks = [run_script(i) for i in range(20)]
    results = await asyncio.gather(*tasks)

    # Each result should be 50 + idx
    for i, result in enumerate(results):
        assert result == 50 + i


@pytest.mark.asyncio
async def test_async_stress_rapid_pause_resume():
    """Stress test with rapid pause/resume in async evaluator."""
    evaluator = AsyncCFOSScriptEvaluator()

    script = "(begin (set x 0) (while (< x 500) (set x (+ x 1))) x)"

    async def pause_resume_loop():
        for _ in range(50):
            await asyncio.sleep(0.001)
            evaluator.pause()
            await asyncio.sleep(0.001)
            evaluator.resume()

    async def run_eval():
        return await evaluator.evaluate_script(script)

    _, result = await asyncio.gather(pause_resume_loop(), run_eval())
    assert result == 500


@pytest.mark.asyncio
async def test_async_stress_interrupt_during_concurrent():
    """Test interrupting during concurrent async evaluations."""
    # Each evaluator has its own interrupt state
    evaluators = [AsyncCFOSScriptEvaluator() for _ in range(5)]

    results = []

    async def run_and_maybe_interrupt(evaluator, idx):
        script = "(begin (set x 0) (while (< x 100) (set x (+ x 1))) x)"
        try:
            result = await evaluator.evaluate_script(script)
            results.append((idx, "completed", result))
        except EvaluationInterrupted:
            results.append((idx, "interrupted", None))

    async def interrupt_some():
        await asyncio.sleep(0.005)
        for i in [1, 3]:  # Interrupt some evaluators
            evaluators[i].interrupt()

    tasks = [run_and_maybe_interrupt(e, i) for i, e in enumerate(evaluators)]
    tasks.append(interrupt_some())

    await asyncio.gather(*tasks)

    # Check we got both completed and interrupted results
    statuses = [r[1] for r in results]
    # At least some should complete (those not interrupted)
    assert "completed" in statuses


def test_sync_stress_shared_evaluator_many_threads():
    """Stress test: many threads using ONE shared evaluator - no external lock needed."""
    evaluator = CFOSScriptEvaluator()

    results = []

    def worker(idx):
        # No external lock needed - evaluator is internally thread-safe
        script = f"(+ 1 {idx})"
        result = evaluator.evaluate(evaluator.parse(script))
        results.append((idx, result))

    threads = []
    for i in range(100):
        t = threading.Thread(target=worker, args=(i,))
        threads.append(t)
        t.start()

    for t in threads:
        t.join()

    # All 100 should complete
    assert len(results) == 100
    for idx, result in results:
        assert result == 1 + idx


@pytest.mark.asyncio
async def test_async_stress_shared_evaluator_many_coroutines():
    """Stress test: many coroutines using ONE shared async evaluator - no external lock needed."""
    evaluator = AsyncCFOSScriptEvaluator()

    async def worker(idx):
        # No external lock needed - evaluator is internally coroutine-safe
        script = f"(+ 1 {idx})"
        return (idx, await evaluator.evaluate_script(script))

    # Run all coroutines concurrently
    tasks = [worker(i) for i in range(100)]
    results = await asyncio.gather(*tasks)

    # All 100 should complete
    assert len(results) == 100
    for idx, result in results:
        assert result == 1 + idx


# ================================================
# Stackless Evaluator Tests
# ================================================


class TestStacklessEvaluatorBasic:
    """Test basic functionality of stackless evaluator."""

    def test_stackless_arithmetic(self):
        """Test basic arithmetic."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("(+ 1 2 3)")
        assert result == 6

    def test_stackless_nested_arithmetic(self):
        """Test nested arithmetic expressions."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("(+ (* 2 3) (+ 1 2))")
        assert result == 9

    def test_stackless_if_true(self):
        """Test if statement with true condition."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("(if (> 5 3) 100 200)")
        assert result == 100

    def test_stackless_if_false(self):
        """Test if statement with false condition."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("(if (< 5 3) 100 200)")
        assert result == 200

    def test_stackless_begin(self):
        """Test begin block returns last value."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("(begin 1 2 3)")
        assert result == 3

    def test_stackless_set_and_read(self):
        """Test variable setting and reading."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("(begin (set x 42) x)")
        assert result == 42

    def test_stackless_while_loop(self):
        """Test while loop."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("""
            (begin 
                (set i 0) 
                (set sum 0)
                (while (< i 5) 
                    (begin 
                        (set sum (+ sum i)) 
                        (set i (+ i 1))))
                sum)
        """)
        assert result == 10  # 0+1+2+3+4

    def test_stackless_for_loop(self):
        """Test for loop."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("""
            (begin
                (set sum 0)
                (for x (list 1 2 3 4)
                    (set sum (+ sum x)))
                sum)
        """)
        assert result == 10

    def test_stackless_lambda(self):
        """Test lambda creation and call."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("""
            (begin
                (set add (lambda (a b) (+ a b)))
                (add 3 4))
        """)
        assert result == 7

    def test_stackless_defun(self):
        """Test function definition and call."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("""
            (begin
                (defun double (x) (* x 2))
                (double 21))
        """)
        assert result == 42.0

    def test_stackless_let(self):
        """Test let bindings."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("(let ((x 10) (y 20)) (+ x y))")
        assert result == 30

    def test_stackless_quote(self):
        """Test quote special form."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("(quote (+ 1 2))")
        assert result == [Symbol("+"), 1, 2]

    def test_stackless_eval(self):
        """Test eval special form."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("(eval (quote (+ 1 2 3)))")
        assert result == 6

    def test_stackless_defmacro(self):
        """Test macro definition and expansion."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("""
            (begin
                (defmacro when (cond body)
                    (if cond body nil))
                (set x 10)
                (eval (when (> x 5) 100)))
        """)
        assert result == 100

    def test_stackless_root(self):
        """Test root special form."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("(begin (set r (root)) (nth r 0))")
        assert result == Symbol("begin")


class TestStacklessEvaluatorClosure:
    """Test closures in stackless evaluator."""

    def test_stackless_closure_capture(self):
        """Test that closures capture their defining environment."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("""
            (begin
                (set make-adder (lambda (n) (lambda (x) (+ x n))))
                (set add5 (make-adder 5))
                (add5 10))
        """)
        assert result == 15

    def test_stackless_recursive_function(self):
        """Test recursive function."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("""
            (begin
                (defun factorial (n)
                    (if (<= n 1)
                        1
                        (* n (factorial (+ n -1)))))
                (factorial 5))
        """)
        assert result == 120.0


class TestStacklessEvaluatorSerialization:
    """Test serialization and deserialization of evaluator state."""

    def test_state_to_json_and_back(self):
        """Test that state can be serialized to JSON and back."""
        evaluator = StacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(+ 1 2 3)")

        # Serialize to JSON
        json_str = state.to_json()

        # Deserialize
        restored_state = EvaluatorState.from_json(json_str)

        # Run to completion
        result = evaluator.run(restored_state)
        assert result == 6

    def test_state_pause_serialize_resume(self):
        """Test pausing, serializing, and resuming evaluation."""
        evaluator = StacklessCFOSScriptEvaluator()

        # Create state for a longer computation
        state = evaluator.create_state("""
            (begin
                (set sum 0)
                (for i (list 1 2 3 4 5)
                    (set sum (+ sum i)))
                sum)
        """)

        # Run a few steps
        for _ in range(10):
            if evaluator.step(state):
                break

        # Serialize state
        json_str = state.to_json()

        # Create a new evaluator (simulating different machine)
        new_evaluator = StacklessCFOSScriptEvaluator()

        # Restore state
        restored_state = EvaluatorState.from_json(json_str)

        # Complete evaluation
        result = new_evaluator.run(restored_state)
        assert result == 15

    def test_closure_serialization(self):
        """Test that closures can be serialized."""
        evaluator = StacklessCFOSScriptEvaluator()

        # Create a closure
        state = evaluator.create_state("(lambda (x) (+ x 10))")
        evaluator.run(state)

        closure = state.result
        assert isinstance(closure, Closure)

        # Serialize
        closure_dict = closure.to_dict()

        # Deserialize
        restored = Closure.from_dict(closure_dict)

        assert restored.params == closure.params
        assert restored.body == closure.body

    def test_symbol_serialization(self):
        """Test that symbols are serialized correctly."""
        evaluator = StacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(quote my-symbol)")
        evaluator.run(state)

        # Serialize and deserialize
        json_str = state.to_json()
        restored = EvaluatorState.from_json(json_str)

        assert isinstance(restored.result, Symbol)
        assert restored.result.value == "my-symbol"

    def test_closure_with_captured_environment(self):
        """Test serializing a closure that captured outer variables."""
        evaluator = StacklessCFOSScriptEvaluator()

        # Create a closure factory that captures a variable
        state = evaluator.create_state("""
            (begin
                (set multiplier 10)
                (set adder (lambda (x) (+ x multiplier)))
                adder)
        """)
        evaluator.run(state)

        closure = state.result
        assert isinstance(closure, Closure)

        # Serialize state (includes the closure with captured env)
        json_str = state.to_json()

        # Deserialize on a new evaluator
        new_evaluator = StacklessCFOSScriptEvaluator()
        restored_state = EvaluatorState.from_json(json_str)

        # Use the restored closure
        new_state = new_evaluator.create_state("(adder 5)")
        new_state.global_env = restored_state.global_env
        result = new_evaluator.run(new_state)

        assert result == 15  # 5 + 10

    def test_defun_serialization(self):
        """Test serializing state with user-defined functions."""
        evaluator = StacklessCFOSScriptEvaluator()

        # Define functions, then serialize mid-computation
        state = evaluator.create_state("""
            (begin
                (defun square (x) (* x x))
                (defun sum-of-squares (a b)
                    (+ (square a) (square b)))
                (set partial (square 3))
                (+ partial (sum-of-squares 4 5)))
        """)

        # Run some steps to get partial defined
        for _ in range(30):
            if evaluator.step(state):
                break

        # Serialize mid-execution
        json_str = state.to_json()

        # Restore and complete
        new_evaluator = StacklessCFOSScriptEvaluator()
        restored_state = EvaluatorState.from_json(json_str)
        result = new_evaluator.run(restored_state)

        # 9 + (16 + 25) = 50
        assert result == 50

    def test_deeply_nested_state(self):
        """Test serializing deeply nested execution state."""
        evaluator = StacklessCFOSScriptEvaluator()

        state = evaluator.create_state("""
            (let ((a 1))
                (let ((b 2))
                    (let ((c 3))
                        (let ((d 4))
                            (begin
                                (set sum 0)
                                (for i (list a b c d)
                                    (set sum (+ sum (* i i))))
                                sum)))))
        """)

        # Run some steps into the nested structure
        for _ in range(20):
            if evaluator.step(state):
                break

        # Serialize
        json_str = state.to_json()

        # Restore and complete
        new_evaluator = StacklessCFOSScriptEvaluator()
        restored_state = EvaluatorState.from_json(json_str)
        result = new_evaluator.run(restored_state)

        # 1 + 4 + 9 + 16 = 30
        assert result == 30

    def test_recursive_function_mid_execution(self):
        """Test serializing during a recursive function call."""
        evaluator = StacklessCFOSScriptEvaluator()

        state = evaluator.create_state("""
            (begin
                (defun factorial (n)
                    (if (<= n 1)
                        1
                        (* n (factorial (- n 1)))))
                (factorial 6))
        """)

        # Run until we're partway through the recursion
        for _ in range(40):
            if evaluator.step(state):
                break

        # Serialize (may be mid-recursion)
        json_str = state.to_json()

        # Restore and complete
        new_evaluator = StacklessCFOSScriptEvaluator()
        restored_state = EvaluatorState.from_json(json_str)
        result = new_evaluator.run(restored_state)

        assert result == 720  # 6!

    def test_multiple_serialize_deserialize_cycles(self):
        """Test multiple serialize/deserialize cycles during one computation."""
        evaluator = StacklessCFOSScriptEvaluator()

        state = evaluator.create_state("""
            (begin
                (set sum 0)
                (for i (list 1 2 3 4 5 6 7 8 9 10)
                    (set sum (+ sum i)))
                sum)
        """)

        # Do multiple serialize/deserialize cycles
        for cycle in range(5):
            # Run a few steps
            for _ in range(10):
                if evaluator.step(state):
                    break

            if state.done:
                break

            # Serialize and deserialize
            json_str = state.to_json()
            state = EvaluatorState.from_json(json_str)

        # Complete if not done
        if not state.done:
            evaluator.run(state)

        assert state.result == 55  # sum 1..10

    def test_serialization_with_lists(self):
        """Test serializing state containing list manipulations.

        This tests that mutable list sharing IS preserved across serialization.
        """
        evaluator = StacklessCFOSScriptEvaluator()

        state = evaluator.create_state("""
            (begin
                (set items (list 1 2 3))
                (append items 4)
                (append items 5)
                (set result (list))
                (for i items
                    (append result (* i 2)))
                result)
        """)

        # Run only 15 steps - before appends are complete
        # This tests that list sharing is preserved across serialization
        for _ in range(15):
            if evaluator.step(state):
                break

        # At this point, items is [1, 2, 3] and appends haven't happened yet
        # The key test is that items in env and results share the same list object

        # Serialize
        json_str = state.to_json()

        # Restore and complete
        new_evaluator = StacklessCFOSScriptEvaluator()
        restored_state = EvaluatorState.from_json(json_str)

        # Verify sharing is preserved
        assert (
            restored_state.global_env.get("items") is restored_state.stack[0].results[0]
        )

        result = new_evaluator.run(restored_state)

        # Thanks to sharing preservation, this now works correctly
        assert result == [2, 4, 6, 8, 10]


class TestAsyncStacklessSerialization:
    """Test async stackless evaluator serialization."""

    @pytest.mark.asyncio
    async def test_async_pause_serialize_resume(self):
        """Test async pause, serialize, and resume."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()

        state = evaluator.create_state("""
            (begin
                (defun fib (n)
                    (if (<= n 1)
                        n
                        (+ (fib (- n 1)) (fib (- n 2)))))
                (fib 10))
        """)

        # Run some steps
        for _ in range(50):
            if await evaluator.step(state):
                break

        # Serialize
        json_str = state.to_json()

        # New evaluator, restore and complete
        new_evaluator = AsyncStacklessCFOSScriptEvaluator()
        restored_state = EvaluatorState.from_json(json_str)
        result = await new_evaluator.run(restored_state)

        assert result == 55  # fib(10)

    @pytest.mark.asyncio
    async def test_async_serialize_with_max_steps(self):
        """Test async serialization with step limits."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()

        state = evaluator.create_state("""
            (begin
                (set sum 0)
                (set i 0)
                (while (< i 100)
                    (begin
                        (set sum (+ sum i))
                        (set i (+ i 1))))
                sum)
        """)

        # Run with max steps (won't complete)
        await evaluator.run(state, max_steps=50)
        assert not state.done

        # Serialize partial state
        json_str = state.to_json()

        # Continue on new evaluator
        new_evaluator = AsyncStacklessCFOSScriptEvaluator()
        restored_state = EvaluatorState.from_json(json_str)

        # Complete execution
        result = await new_evaluator.run(restored_state)

        # sum 0..99 = 4950
        assert result == 4950


class TestStacklessEvaluatorStepExecution:
    """Test step-by-step execution."""

    def test_step_by_step(self):
        """Test that step-by-step execution works."""
        evaluator = StacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(+ 1 2)")

        step_count = 0
        while not state.done:
            evaluator.step(state)
            step_count += 1

        assert state.done
        assert state.result == 3
        assert step_count > 0

    def test_max_steps_limit(self):
        """Test that max_steps limits execution."""
        evaluator = StacklessCFOSScriptEvaluator()

        # Infinite loop
        state = evaluator.create_state("(while t (set x 1))")

        # Run with step limit
        evaluator.run(state, max_steps=100)

        # Should not be done
        assert not state.done

    def test_timeout(self):
        """Test that timeout works."""
        evaluator = StacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(while t (set x 1))")

        with pytest.raises(EvaluationTimeout):
            evaluator.run(state, timeout=0.1)


class TestStacklessEvaluatorInterrupt:
    """Test interrupt and pause functionality."""

    def test_interrupt(self):
        """Test that evaluation can be interrupted."""
        evaluator = StacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(while t (set x 1))")

        result = [None]
        exception = [None]

        def run_eval():
            try:
                result[0] = evaluator.run(state)
            except Exception as e:
                exception[0] = e

        thread = threading.Thread(target=run_eval)
        thread.start()

        time.sleep(0.05)
        evaluator.interrupt()

        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert isinstance(exception[0], EvaluationInterrupted)

        evaluator.reset_interrupt()

    def test_pause_resume(self):
        """Test pause and resume."""
        evaluator = StacklessCFOSScriptEvaluator()
        state = evaluator.create_state("""
            (begin
                (set x 0)
                (while (< x 100)
                    (set x (+ x 1)))
                x)
        """)

        result = [None]

        def run_eval():
            result[0] = evaluator.run(state)

        thread = threading.Thread(target=run_eval)
        thread.start()

        # Pause/resume
        time.sleep(0.01)
        evaluator.pause()
        assert evaluator.is_paused()
        time.sleep(0.02)
        evaluator.resume()

        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert result[0] == 100


class TestAsyncStacklessEvaluator:
    """Test async stackless evaluator."""

    @pytest.mark.asyncio
    async def test_async_stackless_basic(self):
        """Test basic async evaluation."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        result = await evaluator.evaluate_script("(+ 1 2 3)")
        assert result == 6

    @pytest.mark.asyncio
    async def test_async_stackless_defun(self):
        """Test async function definition."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        result = await evaluator.evaluate_script("""
            (begin
                (defun add (a b) (+ a b))
                (add 10 20))
        """)
        assert result == 30

    @pytest.mark.asyncio
    async def test_async_stackless_while(self):
        """Test async while loop."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        result = await evaluator.evaluate_script("""
            (begin
                (set sum 0)
                (set i 0)
                (while (< i 5)
                    (begin
                        (set sum (+ sum i))
                        (set i (+ i 1))))
                sum)
        """)
        assert result == 10

    @pytest.mark.asyncio
    async def test_async_stackless_step_by_step(self):
        """Test async step-by-step execution."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(+ 1 2)")

        step_count = 0
        while not state.done:
            await evaluator.step(state)
            step_count += 1

        assert state.done
        assert state.result == 3
        assert step_count > 0

    @pytest.mark.asyncio
    async def test_async_stackless_serialization(self):
        """Test async serialization and resume."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()

        state = evaluator.create_state("""
            (begin
                (set sum 0)
                (for i (list 1 2 3)
                    (set sum (+ sum i)))
                sum)
        """)

        # Run a few steps
        for _ in range(5):
            if await evaluator.step(state):
                break

        # Serialize
        json_str = state.to_json()

        # New evaluator, restore state
        new_evaluator = AsyncStacklessCFOSScriptEvaluator()
        restored_state = EvaluatorState.from_json(json_str)

        # Complete
        result = await new_evaluator.run(restored_state)
        assert result == 6

    @pytest.mark.asyncio
    async def test_async_stackless_with_async_callbacks(self):
        """Test async evaluator with async callbacks."""

        async def async_double(x):
            await asyncio.sleep(0.01)
            return x * 2

        evaluator = AsyncStacklessCFOSScriptEvaluator(
            async_callbacks={"async-double": async_double}
        )

        result = await evaluator.evaluate_script("(async-double 21)")
        assert result == 42

    @pytest.mark.asyncio
    async def test_async_stackless_interrupt(self):
        """Test async interrupt."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(while t (set x 1))")

        async def run_and_interrupt():
            task = asyncio.create_task(evaluator.run(state))
            await asyncio.sleep(0.05)
            evaluator.interrupt()
            try:
                await task
            except EvaluationInterrupted:
                return True
            return False

        was_interrupted = await run_and_interrupt()
        assert was_interrupted
        evaluator.reset_interrupt()

    @pytest.mark.asyncio
    async def test_async_stackless_concurrent(self):
        """Test concurrent async evaluations."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()

        async def run_script(idx):
            state = evaluator.create_state(f"(+ 1 {idx})")
            result = await evaluator.run(state)
            return (idx, result)

        # Run concurrently
        tasks = [run_script(i) for i in range(10)]
        results = await asyncio.gather(*tasks)

        assert len(results) == 10
        for idx, result in results:
            assert result == 1 + idx


class TestStacklessEvaluatorDefclass:
    """Test class definitions in stackless evaluator."""

    def test_stackless_defclass_basic(self):
        """Test basic class definition."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("""
            (begin
                (defclass Counter
                    (init (self start)
                        (set-attr self "count" start))
                    (incr (self)
                        (set-attr self "count" (+ (get-attr self "count") 1)))
                    (get-count (self)
                        (get-attr self "count")))
                (set c (Counter 10))
                (send c "incr")
                (send c "incr")
                (send c "get-count"))
        """)
        assert result == 12

    def test_stackless_defclass_inheritance(self):
        """Test class inheritance."""
        evaluator = StacklessCFOSScriptEvaluator()
        result = evaluator.evaluate_script("""
            (begin
                (defclass Base
                    (method (self) 10))
                (defclass Child (Base)
                    (method (self) (+ (super self "method") 20)))
                (set obj (Child))
                (send obj "method"))
        """)
        assert result == 30


class TestStacklessVsRecursiveEquivalence:
    """Test that stackless evaluator produces same results as recursive."""

    test_cases = [
        "(+ 1 2 3)",
        "(* 2 3 4)",
        "(if (> 5 3) 100 200)",
        "(begin 1 2 3)",
        "(begin (set x 10) (set y 20) (+ x y))",
        "(let ((a 5) (b 10)) (* a b))",
        """(begin 
            (defun square (x) (* x x))
            (square 7))""",
        """(begin
            (set sum 0)
            (for i (list 1 2 3 4 5)
                (set sum (+ sum i)))
            sum)""",
        """(begin
            (set i 0)
            (while (< i 5)
                (set i (+ i 1)))
            i)""",
        "(eval (quote (+ 10 20)))",
    ]

    @pytest.mark.parametrize("script", test_cases)
    def test_equivalence(self, script):
        """Test that both evaluators produce the same result."""
        recursive = CFOSScriptEvaluator()
        stackless = StacklessCFOSScriptEvaluator()

        recursive_result = recursive.evaluate(recursive.parse(script))
        stackless_result = stackless.evaluate_script(script)

        assert recursive_result == stackless_result, f"Mismatch for {script}"


class TestStacklessLiveModification:
    """Test live code modification with stackless evaluator."""

    def test_stackless_live_modification(self):
        """Test that code can be modified during execution."""
        evaluator = StacklessCFOSScriptEvaluator()

        # Same test as recursive version
        script = """
        (begin
            (set counter 0)
            (set results (list))
            (while (< counter 3)
                (begin
                    (append results counter)
                    (if (= counter 1)
                        (set-nth (nth (nth (root) 3) 2) 1 (quote (append results (* counter 10)))))
                    (set counter (+ counter 1))))
            results)
        """
        result = evaluator.evaluate_script(script)

        # Should be [0, 1, 20] - same as recursive
        assert result == [0, 1, 20]


class TestStacklessThreadSafety:
    """Test thread safety of stackless evaluators."""

    def test_stackless_shared_evaluator_many_threads(self):
        """Stress test: many threads using ONE shared stackless evaluator - no external lock needed."""
        evaluator = StacklessCFOSScriptEvaluator()

        results = []

        def worker(idx):
            # No external lock needed - evaluator is internally thread-safe
            script = f"(+ 1 {idx})"
            result = evaluator.evaluate_script(script)
            results.append((idx, result))

        threads = []
        for i in range(100):
            t = threading.Thread(target=worker, args=(i,))
            threads.append(t)
            t.start()

        for t in threads:
            t.join()

        # All 100 should complete
        assert len(results) == 100
        for idx, result in results:
            assert result == 1 + idx

    def test_stackless_concurrent_complex_scripts(self):
        """Test concurrent execution of more complex scripts."""
        evaluator = StacklessCFOSScriptEvaluator()

        results = []
        errors = []

        def worker(idx):
            try:
                script = f"""
                    (begin
                        (set sum 0)
                        (for i (list 1 2 3 4 5)
                            (set sum (+ sum i)))
                        (+ sum {idx}))
                """
                result = evaluator.evaluate_script(script)
                results.append((idx, result))
            except Exception as e:
                errors.append((idx, e))

        threads = []
        for i in range(50):
            t = threading.Thread(target=worker, args=(i,))
            threads.append(t)
            t.start()

        for t in threads:
            t.join()

        assert len(errors) == 0, f"Errors: {errors}"
        assert len(results) == 50
        for idx, result in results:
            assert result == 15 + idx  # sum(1..5) = 15

    def test_stackless_interrupt_while_running(self):
        """Test that interrupt works correctly with thread safety."""
        evaluator = StacklessCFOSScriptEvaluator()

        exceptions = []

        def run_infinite():
            try:
                evaluator.evaluate_script("(while t (set x 1))")
            except EvaluationInterrupted:
                exceptions.append("interrupted")

        thread = threading.Thread(target=run_infinite)
        thread.start()

        time.sleep(0.05)
        evaluator.interrupt()

        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert len(exceptions) == 1
        assert exceptions[0] == "interrupted"

        evaluator.reset_interrupt()

    def test_evaluator_state_thread_safe_done_access(self):
        """Test that EvaluatorState.done/result are thread-safe for GIL-less Python."""
        evaluator = StacklessCFOSScriptEvaluator()

        # Create a state for a long-running computation
        state = evaluator.create_state(
            "(begin (set x 0) (while (< x 10000) (set x (+ x 1))) x)"
        )

        read_results = []
        errors = []

        def reader():
            """Thread that continuously reads done and result."""
            try:
                for _ in range(1000):
                    done = state.is_done()
                    result = state.get_result()
                    # If done, result must be valid
                    if done:
                        read_results.append(result)
                        break
                    # Small yield to let other thread run
                    time.sleep(0.0001)
            except Exception as e:
                errors.append(e)

        def runner():
            """Thread that runs the evaluation."""
            try:
                evaluator.run(state)
            except Exception as e:
                errors.append(e)

        # Start both threads
        reader_thread = threading.Thread(target=reader)
        runner_thread = threading.Thread(target=runner)

        reader_thread.start()
        runner_thread.start()

        # Wait for the evaluation to finish rather than giving it a fixed
        # budget. 10,000 stackless iterations under the unit lane's coverage
        # tracer on a loaded runner have taken longer than 5s: CI cut it off
        # at x=4937 and x=6574, out of 10000. This test is about done/result
        # consistency, not speed, and pytest-timeout still catches a hang.
        runner_thread.join()
        reader_thread.join()

        assert len(errors) == 0, f"Errors: {errors}"
        assert state.is_done()
        assert state.get_result() == 10000

    def test_evaluator_state_mark_done_atomic(self):
        """Test that mark_done() atomically sets result and done."""
        from txwtf.cfos.script import EvaluatorState

        state = EvaluatorState()

        observations = []

        def reader():
            """Continuously check state consistency."""
            for _ in range(10000):
                done = state.is_done()
                result = state.get_result()
                # Key invariant: if done is True, result must be set
                if done:
                    observations.append(("done_with_result", result))
                    break

        def writer():
            """Mark done with a specific result."""
            time.sleep(0.001)  # Small delay to let reader start
            state.mark_done(42)

        threads = []
        for _ in range(5):
            t = threading.Thread(target=reader)
            threads.append(t)

        writer_thread = threading.Thread(target=writer)

        for t in threads:
            t.start()
        writer_thread.start()

        for t in threads:
            t.join(timeout=2.0)
        writer_thread.join(timeout=2.0)

        # All readers that saw done=True must have seen result=42
        for obs_type, result in observations:
            assert obs_type == "done_with_result"
            assert result == 42, f"Saw done=True but result={result}, expected 42"


class TestAsyncStacklessCoroutineSafety:
    """Test coroutine safety of async stackless evaluator."""

    @pytest.mark.asyncio
    async def test_async_stackless_shared_evaluator_many_coroutines(self):
        """Stress test: many coroutines using ONE shared async stackless evaluator."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()

        async def worker(idx):
            # No external lock needed - evaluator is internally coroutine-safe
            script = f"(+ 1 {idx})"
            return (idx, await evaluator.evaluate_script(script))

        # Run all coroutines concurrently
        tasks = [worker(i) for i in range(100)]
        results = await asyncio.gather(*tasks)

        # All 100 should complete
        assert len(results) == 100
        for idx, result in results:
            assert result == 1 + idx

    @pytest.mark.asyncio
    async def test_async_stackless_concurrent_complex_scripts(self):
        """Test concurrent execution of complex scripts with async evaluator."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()

        async def worker(idx):
            script = f"""
                (begin
                    (set sum 0)
                    (for i (list 1 2 3 4 5)
                        (set sum (+ sum i)))
                    (+ sum {idx}))
            """
            return (idx, await evaluator.evaluate_script(script))

        tasks = [worker(i) for i in range(50)]
        results = await asyncio.gather(*tasks)

        assert len(results) == 50
        for idx, result in results:
            assert result == 15 + idx

    @pytest.mark.asyncio
    async def test_async_stackless_with_async_callbacks_concurrent(self):
        """Test concurrent execution with async callbacks."""
        call_count = [0]

        async def async_increment(x):
            call_count[0] += 1
            await asyncio.sleep(0.01)
            return x + 1

        evaluator = AsyncStacklessCFOSScriptEvaluator(
            async_callbacks={"async-incr": async_increment}
        )

        async def worker(idx):
            return (idx, await evaluator.evaluate_script(f"(async-incr {idx})"))

        tasks = [worker(i) for i in range(20)]
        results = await asyncio.gather(*tasks)

        assert len(results) == 20
        for idx, result in results:
            assert result == idx + 1
        assert call_count[0] == 20

    @pytest.mark.asyncio
    async def test_async_stackless_interrupt_concurrent(self):
        """Test interrupt during concurrent async execution."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()

        interrupted_count = [0]
        completed_count = [0]

        async def run_long_script(idx):
            try:
                # Run a loop that takes many steps
                await evaluator.evaluate_script(
                    f"(begin (set x 0) (while (< x 100) (set x (+ x 1))) {idx})"
                )
                completed_count[0] += 1
            except EvaluationInterrupted:
                interrupted_count[0] += 1

        async def interrupt_after_delay():
            await asyncio.sleep(0.05)
            evaluator.interrupt()

        # Start interrupt task
        interrupt_task = asyncio.create_task(interrupt_after_delay())

        # Run multiple scripts (some will complete, some will be interrupted)
        tasks = [run_long_script(i) for i in range(10)]
        await asyncio.gather(*tasks, return_exceptions=True)

        await interrupt_task

        # At least some should have been interrupted or completed
        assert interrupted_count[0] + completed_count[0] == 10

        evaluator.reset_interrupt()


# =============================================================================
# Tests for on_complete Callback Feature
# =============================================================================


class TestEvaluatorCallbacks:
    """Tests for the on_complete callback functionality in all evaluators."""

    def test_sync_evaluator_callback(self):
        """Test on_complete callback in sync CFOSScriptEvaluator."""
        evaluator = CFOSScriptEvaluator()
        callback_results = []

        def on_complete(result):
            callback_results.append(result)

        result = evaluator.evaluate(
            evaluator.parse("(+ 1 2 3)"), on_complete=on_complete
        )

        assert result == 6
        assert len(callback_results) == 1
        assert callback_results[0] == 6

    def test_sync_evaluator_callback_with_complex_result(self):
        """Test callback with complex return value."""
        evaluator = CFOSScriptEvaluator()
        callback_results = []

        def on_complete(result):
            callback_results.append(result)

        script = "(begin (set x 10) (set y 20) (list x y (+ x y)))"
        result = evaluator.evaluate(evaluator.parse(script), on_complete=on_complete)

        assert result == [10, 20, 30]
        assert callback_results[0] == [10, 20, 30]

    def test_sync_evaluator_callback_modifies_state(self):
        """Test that callback can modify external state."""
        evaluator = CFOSScriptEvaluator()
        state = {"processed": False, "value": None}

        def on_complete(result):
            state["processed"] = True
            state["value"] = result * 2

        evaluator.evaluate(evaluator.parse("(* 5 5)"), on_complete=on_complete)

        assert state["processed"] is True
        assert state["value"] == 50  # 25 * 2

    def test_sync_evaluator_no_callback(self):
        """Test that evaluation works normally without callback."""
        evaluator = CFOSScriptEvaluator()
        result = evaluator.evaluate(evaluator.parse("(+ 1 1)"))
        assert result == 2

    @pytest.mark.asyncio
    async def test_async_evaluator_sync_callback(self):
        """Test sync on_complete callback in async evaluator."""
        evaluator = AsyncCFOSScriptEvaluator()
        callback_results = []

        def on_complete(result):
            callback_results.append(result)

        result = await evaluator.evaluate(
            evaluator.parse("(+ 10 20)"), on_complete=on_complete
        )

        assert result == 30
        assert len(callback_results) == 1
        assert callback_results[0] == 30

    @pytest.mark.asyncio
    async def test_async_evaluator_async_callback(self):
        """Test async on_complete callback in async evaluator."""
        evaluator = AsyncCFOSScriptEvaluator()
        callback_results = []

        async def on_complete(result):
            await asyncio.sleep(0.01)  # Simulate async operation
            callback_results.append(result)

        result = await evaluator.evaluate(
            evaluator.parse("(* 3 4)"), on_complete=on_complete
        )

        assert result == 12
        assert len(callback_results) == 1
        assert callback_results[0] == 12

    @pytest.mark.asyncio
    async def test_async_evaluator_evaluate_script_callback(self):
        """Test callback works with evaluate_script method."""
        evaluator = AsyncCFOSScriptEvaluator()
        callback_results = []

        def on_complete(result):
            callback_results.append(result)

        result = await evaluator.evaluate_script("(- 100 50)", on_complete=on_complete)

        assert result == 50
        assert callback_results[0] == 50

    def test_stackless_evaluator_callback(self):
        """Test on_complete callback in stackless evaluator."""
        evaluator = StacklessCFOSScriptEvaluator()
        callback_results = []

        def on_complete(result):
            callback_results.append(result)

        result = evaluator.evaluate_script("(+ 5 5 5)", on_complete=on_complete)

        assert result == 15
        assert len(callback_results) == 1
        assert callback_results[0] == 15

    def test_stackless_evaluator_run_callback(self):
        """Test callback works with run method."""
        evaluator = StacklessCFOSScriptEvaluator()
        callback_results = []

        def on_complete(result):
            callback_results.append(result)

        state = evaluator.create_state(
            "(begin (set x 1) (while (< x 5) (set x (+ x 1))) x)"
        )
        result = evaluator.run(state, on_complete=on_complete)

        assert result == 5
        assert callback_results[0] == 5

    def test_stackless_evaluator_callback_not_called_if_not_done(self):
        """Test that callback is not called if evaluation isn't complete."""
        evaluator = StacklessCFOSScriptEvaluator()
        callback_results = []

        def on_complete(result):
            callback_results.append(result)

        state = evaluator.create_state(
            "(begin (set x 0) (while (< x 1000) (set x (+ x 1))) x)"
        )
        result = evaluator.run(
            state, max_steps=10, on_complete=on_complete
        )  # Won't finish

        # Callback should not be called since evaluation isn't done
        assert not state.done
        assert len(callback_results) == 0

    @pytest.mark.asyncio
    async def test_async_stackless_evaluator_sync_callback(self):
        """Test sync callback in async stackless evaluator."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        callback_results = []

        def on_complete(result):
            callback_results.append(result)

        result = await evaluator.evaluate_script("(/ 100 5)", on_complete=on_complete)

        assert result == 20
        assert len(callback_results) == 1
        assert callback_results[0] == 20

    @pytest.mark.asyncio
    async def test_async_stackless_evaluator_async_callback(self):
        """Test async callback in async stackless evaluator."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        callback_results = []

        async def on_complete(result):
            await asyncio.sleep(0.01)
            callback_results.append(("processed", result))

        result = await evaluator.evaluate_script("(* 7 8)", on_complete=on_complete)

        assert result == 56
        assert len(callback_results) == 1
        assert callback_results[0] == ("processed", 56)

    @pytest.mark.asyncio
    async def test_async_stackless_run_callback(self):
        """Test callback works with async stackless run method."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        callback_results = []

        async def on_complete(result):
            callback_results.append(result)

        state = evaluator.create_state("(+ 1 2 3 4 5)")
        result = await evaluator.run(state, on_complete=on_complete)

        assert result == 15
        assert callback_results[0] == 15

    def test_multiple_evaluations_with_callbacks(self):
        """Test that callbacks work correctly across multiple evaluations."""
        evaluator = CFOSScriptEvaluator()
        callback_results = []

        for i in range(5):

            def on_complete(result, idx=i):
                callback_results.append((idx, result))

            evaluator.evaluate(evaluator.parse(f"(+ {i} {i})"), on_complete=on_complete)

        assert len(callback_results) == 5
        for idx, (recorded_idx, result) in enumerate(callback_results):
            assert recorded_idx == idx
            assert result == idx + idx


# =============================================================================
# Tests for Evaluation Statistics Feature
# =============================================================================


class TestEvaluationStats:
    """Tests for the EvaluationStats functionality in all evaluators."""

    def test_sync_evaluator_stats_basic(self):
        """Test basic stats are available after sync evaluation."""
        evaluator = CFOSScriptEvaluator()
        result = evaluator.evaluate(evaluator.parse("(+ 1 2 3)"))

        stats = evaluator.get_stats()
        assert stats is not None
        assert stats.get_step_count() > 0
        assert stats.get_start_time() is not None
        assert stats.get_end_time() is not None
        assert stats.is_complete()
        assert stats.get_elapsed_time() >= 0

    def test_sync_evaluator_stats_step_count_increases(self):
        """Test that step count increases with complexity."""
        evaluator = CFOSScriptEvaluator()

        # Simple expression
        evaluator.evaluate(evaluator.parse("1"))
        simple_steps = evaluator.get_stats().get_step_count()

        # More complex expression
        evaluator.evaluate(evaluator.parse("(begin (set x 1) (set y 2) (+ x y))"))
        complex_steps = evaluator.get_stats().get_step_count()

        assert complex_steps > simple_steps

    def test_sync_evaluator_stats_timestamps_order(self):
        """Test that start_time <= end_time."""
        evaluator = CFOSScriptEvaluator()
        evaluator.evaluate(evaluator.parse("(+ 1 2)"))

        stats = evaluator.get_stats()
        assert stats.get_start_time() <= stats.get_end_time()

    def test_sync_evaluator_end_time_before_complete_raises(self):
        """Test that get_end_time raises before evaluation completes."""
        from txwtf.cfos.script import EvaluationStats, EvaluationNotComplete

        stats = EvaluationStats()
        stats._start()  # Start but don't complete

        with pytest.raises(EvaluationNotComplete):
            stats.get_end_time()

    def test_sync_evaluator_stats_reset_between_evaluations(self):
        """Test that stats reset for each new evaluation."""
        evaluator = CFOSScriptEvaluator()

        # First evaluation
        evaluator.evaluate(evaluator.parse("(+ 1 2 3 4 5 6 7 8 9 10)"))
        first_start = evaluator.get_stats().get_start_time()

        import time

        time.sleep(0.01)  # Small delay

        # Second evaluation
        evaluator.evaluate(evaluator.parse("(+ 1 1)"))
        second_start = evaluator.get_stats().get_start_time()

        assert second_start > first_start

    @pytest.mark.asyncio
    async def test_async_evaluator_stats_basic(self):
        """Test basic stats are available after async evaluation."""
        evaluator = AsyncCFOSScriptEvaluator()
        await evaluator.evaluate(evaluator.parse("(+ 10 20)"))

        stats = evaluator.get_stats()
        assert stats is not None
        assert stats.get_step_count() > 0
        assert stats.get_start_time() is not None
        assert stats.get_end_time() is not None
        assert stats.is_complete()

    @pytest.mark.asyncio
    async def test_async_evaluator_stats_concurrent_access(self):
        """Test that stats can be accessed safely from another coroutine."""
        evaluator = AsyncCFOSScriptEvaluator()

        async def check_stats_during_eval():
            await asyncio.sleep(0.001)
            stats = evaluator.get_stats()
            if stats:
                # Stats should be accessible during evaluation
                _ = stats.get_step_count()
                _ = stats.get_start_time()

        # Run evaluation and stats check concurrently
        await asyncio.gather(
            evaluator.evaluate(evaluator.parse("(begin (+ 1 2) (+ 3 4) (+ 5 6))")),
            check_stats_during_eval(),
        )

    def test_stackless_evaluator_stats_basic(self):
        """Test basic stats for stackless evaluator."""
        evaluator = StacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(+ 1 2 3)")
        evaluator.run(state)

        # Stats from evaluator
        stats = evaluator.get_stats()
        assert stats is not None
        assert stats.get_step_count() > 0

        # Stats from state
        state_stats = state.get_stats()
        assert state_stats is not None
        assert state_stats.get_step_count() > 0
        assert state_stats.is_complete()

    def test_stackless_evaluator_stats_thread_safe_access(self):
        """Test that stats can be accessed from another thread during evaluation."""
        import threading

        evaluator = StacklessCFOSScriptEvaluator()
        state = evaluator.create_state(
            "(begin (set n 0) (while (< n 1000) (set n (+ n 1))) n)"
        )

        accessed_stats = []
        error_occurred = [False]

        def check_stats():
            try:
                for _ in range(10):
                    import time

                    time.sleep(0.001)
                    stats = state.get_stats()
                    accessed_stats.append(
                        {
                            "steps": stats.get_step_count(),
                            "start": stats.get_start_time(),
                        }
                    )
            except Exception:
                error_occurred[0] = True

        check_thread = threading.Thread(target=check_stats)
        check_thread.start()

        evaluator.run(state)
        check_thread.join()

        assert not error_occurred[0]
        assert len(accessed_stats) > 0

    def test_stackless_evaluator_step_by_step_stats(self):
        """Test stats update with each step in stackless evaluator."""
        evaluator = StacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(+ 1 2)")

        # Start tracking
        state.stats._start()

        step_counts = []
        while not state.done:
            evaluator.step(state)
            step_counts.append(state.stats.get_step_count())

        # Each step should increment the counter
        for i, count in enumerate(step_counts):
            assert count == i + 1

    def test_stackless_evaluator_stats_serialization(self):
        """Test that stats are serialized with state."""
        evaluator = StacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(+ 1 2 3)")
        evaluator.run(state)

        # Serialize and deserialize
        json_str = state.to_json()
        restored_state = EvaluatorState.from_json(json_str)

        # Stats should be preserved
        assert restored_state.stats.get_step_count() == state.stats.get_step_count()
        assert restored_state.stats.get_start_time() == state.stats.get_start_time()
        assert restored_state.stats.get_end_time() == state.stats.get_end_time()

    @pytest.mark.asyncio
    async def test_async_stackless_evaluator_stats_basic(self):
        """Test basic stats for async stackless evaluator."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(* 2 3 4)")
        await evaluator.run(state)

        stats = state.get_stats()
        assert stats is not None
        assert stats.get_step_count() > 0
        assert stats.is_complete()
        assert stats.get_elapsed_time() >= 0

    @pytest.mark.asyncio
    async def test_async_stackless_stats_during_evaluation(self):
        """Test accessing stats during async evaluation."""
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(begin (+ 1 2) (+ 3 4) (* 5 6))")

        # Start stats tracking before running
        state.stats._start()

        accessed_steps = []

        async def run_and_monitor():
            while not state.done:
                await evaluator.step(state)
                accessed_steps.append(state.stats.get_step_count())

        await run_and_monitor()

        # Should have captured increasing step counts
        assert len(accessed_steps) > 0
        for i, steps in enumerate(accessed_steps):
            assert steps == i + 1

    def test_stats_elapsed_time_during_evaluation(self):
        """Test get_elapsed_time works during evaluation."""
        from txwtf.cfos.script import EvaluationStats
        import time

        stats = EvaluationStats()

        # Before start
        assert stats.get_elapsed_time() == 0.0

        # After start, before complete
        stats._start()
        time.sleep(0.01)
        elapsed = stats.get_elapsed_time()
        assert elapsed > 0

        # After complete
        stats._complete()
        final_elapsed = stats.get_elapsed_time()
        assert final_elapsed >= elapsed

    def test_stats_to_dict_and_from_dict(self):
        """Test stats serialization and deserialization."""
        from txwtf.cfos.script import EvaluationStats
        import time

        stats = EvaluationStats()
        stats._start()
        time.sleep(0.01)
        stats.increment_step()
        stats.increment_step()
        stats.increment_step()
        stats._complete()

        # Serialize
        data = stats.to_dict()
        assert "step_count" in data
        assert "start_time" in data
        assert "end_time" in data

        # Deserialize
        restored = EvaluationStats.from_dict(data)
        assert restored.get_step_count() == 3
        assert restored.get_start_time() == stats.get_start_time()
        assert restored.get_end_time() == stats.get_end_time()

    def test_sync_evaluator_stats_on_exception(self):
        """Test that stats are available even after an exception."""
        evaluator = CFOSScriptEvaluator()

        try:
            evaluator.evaluate(evaluator.parse("(undefined-function)"))
        except Exception:
            pass

        stats = evaluator.get_stats()
        assert stats.is_complete()
        assert stats.get_end_time() is not None

    def test_stackless_max_steps_uses_stats(self):
        """Test that max_steps limit uses stats step count."""
        evaluator = StacklessCFOSScriptEvaluator()
        state = evaluator.create_state("(begin (set n 0) (while t (set n (+ n 1))))")

        # Run with a step limit
        try:
            evaluator.run(state, max_steps=100)
        except:
            pass

        # Should have stopped around 100 steps
        assert state.stats.get_step_count() >= 100
