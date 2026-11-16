"""
CFOS Scripting Language: A Compact S-Expression-Based DSL for Crypto Financial Operations

Overview:
This module implements a domain-specific language (DSL) for CFOS (Crypto Financial Operating System), an open-source architecture for private exchanges and liquidity access. The DSL is based on S-expressions (nested lists) for simplicity and extensibility, allowing users to define custom workflows like liquidity routing, exchange configurations, or automated trades.

Key Features:
- **S-Expression Syntax**: Programs are Python lists; if the first element is a string, it's a callback lookup; otherwise, return the list.
- **Evaluation Semantics**: Recursive evaluation with lexical scoping, closures, and global read access.
- **Control Flow**: Special forms like 'if', 'begin', 'while', 'for', 'let', 'lambda', 'return'.
- **Object-Oriented Support**: 'defclass' for classes with methods, init/finalize, inheritance, attribute access ('get-attr'/'set-attr'), method invocation ('send'), and 'super'.
- **Python Interoperability**: Returned functions/classes/instances support dot notation (e.g., inst.method()) via wrap_to_py.
- **Security**: Built-ins run under RestrictedPython; no unsafe ops.
- **Extensibility**: Define callbacks/macros as S-expressions; closures capture defining scopes.

Usage:
- Instantiate CFOSScriptEvaluator(custom_callbacks=..., etc.).
- Parse with evaluator.parse(script).
- Evaluate with evaluator.evaluate(expr, env={}).
- Wrap returned objects with evaluator.wrap_to_py(obj) for Pythonic access.

For Sphinx docs, use autodoc on functions/classes.
"""

import sexpdata  # pip install sexpdata
from RestrictedPython import compile_restricted
from RestrictedPython.Guards import safe_globals
from functools import reduce
import operator
import threading
import asyncio
import json
import copy
from dataclasses import dataclass, field
from typing import Any, Optional, List, Dict


class Symbol:
    """Represents a symbol in S-expressions for variable/callback names."""

    def __init__(self, value):
        self.value = value

    def __repr__(self):
        return f"Symbol({self.value})"

    def __eq__(self, other):
        return isinstance(other, Symbol) and self.value == other.value


class ReturnException(Exception):
    """Exception for early return from functions."""

    def __init__(self, value):
        self.value = value


class EvaluationInterrupted(Exception):
    """Exception raised when evaluation is interrupted by calling interrupt()."""

    pass


class EvaluationTimeout(Exception):
    """Exception raised when evaluation exceeds the specified timeout."""

    pass


class EvaluationNotComplete(Exception):
    """Exception raised when accessing end statistics before evaluation is complete."""

    pass


# =============================================================================
# Evaluation Statistics - Thread-Safe Tracking of Evaluation Metrics
# =============================================================================


@dataclass
class EvaluationStats:
    """
    Thread-safe statistics for tracking evaluation metrics.

    Tracks:
    - step_count: Number of evaluation steps executed
    - start_time: Timestamp when evaluation started (Unix timestamp)
    - end_time: Timestamp when evaluation completed (Unix timestamp, None if not complete)

    All accessors are thread-safe for concurrent access from other threads/coroutines.
    """

    _step_count: int = field(default=0, repr=False)
    _start_time: float = field(default=None, repr=False)
    _end_time: float = field(default=None, repr=False)
    _lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )

    def get_step_count(self) -> int:
        """Thread-safe access to the current step count."""
        with self._lock:
            return self._step_count

    def get_start_time(self) -> float:
        """Thread-safe access to the start timestamp."""
        with self._lock:
            return self._start_time

    def get_end_time(self) -> float:
        """
        Thread-safe access to the end timestamp.

        Raises:
            EvaluationNotComplete: If evaluation has not completed yet.
        """
        with self._lock:
            if self._end_time is None:
                raise EvaluationNotComplete(
                    "Evaluation has not completed. End time is not available."
                )
            return self._end_time

    def is_complete(self) -> bool:
        """Thread-safe check if evaluation has completed."""
        with self._lock:
            return self._end_time is not None

    def get_elapsed_time(self) -> float:
        """
        Get the elapsed time in seconds.

        If evaluation is complete, returns total time.
        If evaluation is in progress, returns time elapsed so far.
        If evaluation hasn't started, returns 0.0.
        """
        import time

        with self._lock:
            if self._start_time is None:
                return 0.0
            end = self._end_time if self._end_time is not None else time.time()
            return end - self._start_time

    def increment_step(self):
        """Thread-safe increment of step count."""
        with self._lock:
            self._step_count += 1

    def _start(self):
        """Mark evaluation as started with current timestamp."""
        import time

        with self._lock:
            self._start_time = time.time()
            self._step_count = 0
            self._end_time = None

    def _complete(self):
        """Mark evaluation as complete with current timestamp."""
        import time

        with self._lock:
            self._end_time = time.time()

    def to_dict(self) -> dict:
        """Serialize stats to a dictionary."""
        with self._lock:
            return {
                "step_count": self._step_count,
                "start_time": self._start_time,
                "end_time": self._end_time,
            }

    @staticmethod
    def from_dict(data: dict) -> "EvaluationStats":
        """Reconstruct stats from a dictionary."""
        stats = EvaluationStats()
        stats._step_count = data.get("step_count", 0)
        stats._start_time = data.get("start_time")
        stats._end_time = data.get("end_time")
        return stats


# =============================================================================
# Common Parsing Mixin - Reduces Code Duplication Across Evaluators
# =============================================================================


class ParserMixin:
    """
    Mixin providing common parsing functionality for all CFOS evaluators.

    This consolidates the parse() method and symbol conversion logic that
    was duplicated across all four evaluator classes.
    """

    @staticmethod
    def _convert_symbols(obj):
        """Convert sexpdata symbols to our Symbol class."""
        if isinstance(obj, sexpdata.Symbol):
            return Symbol(obj.value())
        elif obj is True:
            return Symbol("t")
        elif obj is False:
            return Symbol("nil")
        elif isinstance(obj, sexpdata.Quoted):
            return [Symbol("quote"), ParserMixin._convert_symbols(obj[0])]
        elif isinstance(obj, list):
            if obj == []:
                return Symbol("nil")
            return [ParserMixin._convert_symbols(item) for item in obj]
        else:
            return obj

    def parse(self, script: str) -> list:
        """
        Parse an S-expression string into nested lists using sexpdata.
        Converts symbols to Symbol objects for evaluation.
        Supports multiple top-level expressions (wrapped in implicit begin).
        """
        try:
            parsed_list = sexpdata.parse(script)
            if len(parsed_list) == 1:
                return ParserMixin._convert_symbols(parsed_list[0])
            else:
                return [Symbol("begin")] + [
                    ParserMixin._convert_symbols(expr) for expr in parsed_list
                ]
        except Exception as e:
            raise ValueError(f"Parsing error: {e}")


class SymbolLookupMixin:
    """
    Mixin providing common symbol lookup functionality.

    This consolidates the _lookup_symbol() method that was duplicated
    across all evaluator classes.
    """

    def _lookup_symbol(self, name: str, env: dict, state=None):
        """
        Traverse env chain for symbol lookup, supporting closures and globals.

        Args:
            name: The symbol name to look up
            env: The environment dict to search
            state: Optional evaluator state (used by stackless evaluators for global_env)

        Returns:
            The value bound to the symbol

        Raises:
            NameError: If the symbol is not found
        """
        current = env
        while current is not None:
            if name in current:
                return current[name]
            current = current.get("__outer__", None)

        # For stackless evaluators, also check global_env
        if (
            state is not None
            and hasattr(state, "global_env")
            and name in state.global_env
        ):
            return state.global_env[name]

        raise NameError(f"Undefined variable: {name}")

    def _substitute(self, expr, subst_map: dict):
        """
        Recursively substitute symbols in expr according to subst_map.
        Used for macro expansion - replaces parameter symbols with their argument values.
        """
        if isinstance(expr, Symbol):
            if expr.value in subst_map:
                return subst_map[expr.value]
            return expr
        elif isinstance(expr, list):
            return [self._substitute(item, subst_map) for item in expr]
        else:
            return expr


class CFOSScriptEvaluator(ParserMixin, SymbolLookupMixin):
    """Class encapsulating DSL parsing and evaluation with isolated contexts."""

    def __init__(
        self,
        built_in_sources=None,
        cfos_callback_sources=None,
        cfos_macro_sources=None,
        special_forms=None,
    ):
        self.built_in_callbacks = load_restricted_functions(
            built_in_sources or BUILT_IN_SOURCES
        )
        self.special_forms = special_forms or self._define_special_forms()
        self.cfos_callbacks = self._load_s_expr_functions(cfos_callback_sources or {})
        self.cfos_macros = self._load_s_expr_functions(cfos_macro_sources or {})
        self.user_macros = {}  # User-defined macros via defmacro
        self._interrupted = False
        self._paused = False
        self._pause_event = threading.Event()
        self._pause_event.set()  # Not paused initially
        self._lock = threading.Lock()  # For interrupt/pause state
        self._eval_lock = threading.RLock()  # For serializing evaluate() calls
        self._root_expr = None  # Root expression for (root) special form
        self._stats = EvaluationStats()  # Evaluation statistics

    # === Statistics API ===

    def get_stats(self) -> EvaluationStats:
        """
        Get the evaluation statistics object.

        Returns:
            EvaluationStats object with thread-safe accessors for:
            - get_step_count(): Number of evaluation steps executed
            - get_start_time(): Unix timestamp when evaluation started
            - get_end_time(): Unix timestamp when evaluation completed (raises if not complete)
            - get_elapsed_time(): Elapsed time in seconds (works during and after evaluation)
            - is_complete(): Whether evaluation has completed
        """
        return self._stats

    def pause(self):
        """
        Pause the current evaluation from another thread.

        This method is thread-safe and can be called from any thread.
        The evaluation will block at the next check point until resume() is called.
        """
        with self._lock:
            self._paused = True
            self._pause_event.clear()

    def resume(self):
        """
        Resume a paused evaluation.

        This method is thread-safe and can be called from any thread.
        """
        with self._lock:
            self._paused = False
            self._pause_event.set()

    def is_paused(self):
        """Check if the evaluator is currently paused."""
        with self._lock:
            return self._paused

    def interrupt(self):
        """
        Interrupt the current evaluation from another thread.

        This method is thread-safe and can be called from any thread.
        The evaluation will raise EvaluationInterrupted at the next check point.
        """
        with self._lock:
            self._interrupted = True

    def reset_interrupt(self):
        """Reset the interrupt flag to allow new evaluations."""
        with self._lock:
            self._interrupted = False

    def _check_interrupted(self):
        """Check if evaluation has been interrupted or paused."""
        with self._lock:
            if self._interrupted:
                raise EvaluationInterrupted("Evaluation was interrupted")
        # Wait if paused (outside of lock to avoid deadlock)
        self._pause_event.wait()

    def _define_special_forms(self):
        def do_if(args, env):
            self._check_interrupted()
            if self._evaluate_internal(args[0], env):
                return self._evaluate_internal(args[1], env)
            elif len(args) > 2:
                return self._evaluate_internal(args[2], env)
            return None

        def do_begin(args, env):
            if not args:
                return None
            res = None
            for a in args:
                self._check_interrupted()
                res = self._evaluate_internal(a, env)
            return res

        def do_while(args, env):
            while self._evaluate_internal(args[0], env):
                self._check_interrupted()
                self._evaluate_internal(args[1], env)
            return None

        def do_for(args, env):
            for env[args[0].value] in self._evaluate_internal(args[1], env):
                self._check_interrupted()
                self._evaluate_internal(args[2], env)
            return None

        def do_set(args, env):
            name = args[0].value
            value = self._evaluate_internal(args[1], env)
            # Always set in the current local scope
            env[name] = value
            return value

        def do_quote(args, env):
            return args[0]

        def do_lambda(args, env):
            def closure(*c_args, closure_env=env):
                local_env = {"__outer__": closure_env}
                param_list = args[0]
                # Handle empty param list (parsed as Symbol('nil'))
                if isinstance(param_list, Symbol) and param_list.value == "nil":
                    param_list = []
                if len(param_list) > 0:
                    if param_list[0].value == "&rest":
                        local_env[param_list[1].value] = list(c_args)
                    else:
                        if len(c_args) != len(param_list):
                            raise TypeError("Arg mismatch")
                        local_env.update(zip([a.value for a in param_list], c_args))
                else:
                    if len(c_args) != 0:
                        raise TypeError("Arg mismatch")
                try:
                    res = None
                    for b in args[1:]:
                        self._check_interrupted()
                        res = self._evaluate_internal(b, local_env)
                    return res
                except ReturnException as e:
                    return e.value

            return closure

        def do_return(args, env):
            raise ReturnException(self._evaluate_internal(args[0], env))

        def do_let(args, env):
            local_env = {"__outer__": env}
            for b in args[0]:
                local_env[b[0].value] = self._evaluate_internal(b[1], local_env)
            return do_begin(args[1:], local_env)

        def do_super(args, env):
            method_name = args[1].value if isinstance(args[1], Symbol) else args[1]
            return self.built_in_callbacks["send"](
                self._evaluate_internal(args[0], env),
                method_name,
                *[self._evaluate_internal(a, env) for a in args[2:]],
                super=True,
            )

        def do_defun(args, env):
            # (defun name (params...) body...)
            name = args[0].value
            params = args[1]
            body = args[2:]
            # Create a lambda with the given params and body
            lambda_expr = [Symbol("lambda"), params] + list(body)
            func = self._evaluate_internal(lambda_expr, env)
            env[name] = func
            return func

        def do_defclass(args, env):
            # (defclass name [(super)] (method_name (params...) body...)...)
            name = args[0].value
            rest = args[1:]

            # Check if first item after name is a symbol (parent class reference)
            super_cls_dict = None
            methods_start = 0
            if rest and isinstance(rest[0], Symbol):
                super_constructor = self._lookup_symbol(rest[0].value, env)
                # The class dict is attached to the constructor
                super_cls_dict = getattr(super_constructor, "_cls_dict", None)
                methods_start = 1
            elif (
                rest
                and isinstance(rest[0], list)
                and rest[0]
                and isinstance(rest[0][0], Symbol)
            ):
                # Could be (ParentClass) syntax
                first = rest[0]
                if len(first) == 1 and isinstance(first[0], Symbol):
                    super_constructor = self._lookup_symbol(first[0].value, env)
                    super_cls_dict = getattr(super_constructor, "_cls_dict", None)
                    methods_start = 1

            methods = rest[methods_start:]

            # Create class dict
            cls = self.built_in_callbacks["dict"]()
            if super_cls_dict is not None:
                self.built_in_callbacks["set-attr"](cls, "__super__", super_cls_dict)

            # Default init and finalize
            if "init" not in [m[0].value for m in methods if isinstance(m, list) and m]:

                def default_init(self_inst, *init_args, super_cls_dict=super_cls_dict):
                    if super_cls_dict:
                        super_init = self.built_in_callbacks["get-attr"](
                            super_cls_dict, "init"
                        )
                        super_init(self_inst, *init_args)
                    return self_inst

                self.built_in_callbacks["set-attr"](cls, "init", default_init)

            if "finalize" not in [
                m[0].value for m in methods if isinstance(m, list) and m
            ]:

                def default_finalize(self_inst, super_cls_dict=super_cls_dict):
                    if super_cls_dict:
                        super_fin = self.built_in_callbacks["get-attr"](
                            super_cls_dict, "finalize"
                        )
                        super_fin(self_inst)
                    return None

                self.built_in_callbacks["set-attr"](cls, "finalize", default_finalize)

            # Process method definitions
            for method in methods:
                if isinstance(method, list) and method:
                    method_name = method[0].value
                    method_params = method[1]
                    method_body = method[2:]
                    # Create method as lambda (first param is always self)
                    lambda_expr = [Symbol("lambda"), method_params] + list(method_body)
                    method_func = self._evaluate_internal(lambda_expr, env)
                    self.built_in_callbacks["set-attr"](cls, method_name, method_func)

            # Create constructor function
            def constructor(*init_args, cls_ref=cls):
                self_inst = self.built_in_callbacks["dict"]()
                self.built_in_callbacks["set-attr"](self_inst, "__class__", cls_ref)
                init_func = self.built_in_callbacks["get-attr"](cls_ref, "init")
                init_func(self_inst, *init_args)
                return self_inst

            # Attach class dict to constructor for inheritance lookup
            constructor._cls_dict = cls

            env[name] = constructor
            return constructor

        def do_defmacro(args, env):
            # (defmacro name (params...) body...)
            # Macros perform syntactic substitution: they substitute unevaluated arguments
            # into the macro body template and return the resulting code (unevaluated).
            # Use (eval ...) to evaluate the returned code.
            name = args[0].value
            params = args[1]
            # Handle empty param list (parsed as Symbol('nil'))
            if isinstance(params, Symbol) and params.value == "nil":
                params = []
            body = args[2] if len(args) == 3 else [Symbol("begin")] + list(args[2:])
            # Store macro definition (params and body template)
            self.user_macros[name] = {"params": params, "body": body}
            return Symbol(name)

        def do_eval(args, env):
            # (eval expr) - evaluate an expression (useful for macro results or quoted code)
            expr = self._evaluate_internal(args[0], env)
            return self._evaluate_internal(expr, env)

        def do_root(args, env):
            # (root) - return the root expression passed to the evaluator
            return self._root_expr

        return {
            "if": lambda args, env: do_if(args, env),
            "begin": lambda args, env: do_begin(args, env),
            "while": lambda args, env: do_while(args, env),
            "for": lambda args, env: do_for(args, env),
            "set": lambda args, env: do_set(args, env),
            "quote": lambda args, env: do_quote(args, env),
            "lambda": lambda args, env: do_lambda(args, env),
            "return": lambda args, env: do_return(args, env),
            "let": lambda args, env: do_let(args, env),
            "super": lambda args, env: do_super(args, env),
            "defun": lambda args, env: do_defun(args, env),
            "defclass": lambda args, env: do_defclass(args, env),
            "defmacro": lambda args, env: do_defmacro(args, env),
            "eval": lambda args, env: do_eval(args, env),
            "root": lambda args, env: do_root(args, env),
        }

    # parse() method is inherited from ParserMixin

    def evaluate(self, expr, env: dict = None, timeout: float = None, on_complete=None):
        """
        Recursively evaluate an S-expression in the given environment.

        This method is thread-safe - only one evaluation can run at a time
        per evaluator instance. Concurrent calls will block until the previous
        evaluation completes.

        Args:
            expr: The S-expression to evaluate
            env: The environment dict (defaults to empty)
            timeout: Optional timeout in seconds. If exceeded, raises EvaluationTimeout.
            on_complete: Optional callback function that takes a single argument (the result).
                         Called when evaluation completes successfully.

        Returns:
            The result of evaluation

        Raises:
            EvaluationTimeout: If timeout is exceeded
            EvaluationInterrupted: If interrupt() was called during evaluation
        """
        with self._eval_lock:
            # Store root expression for (root) special form
            self._root_expr = expr
            # Reset and start statistics tracking
            self._stats._start()
            try:
                if timeout is not None:
                    result = self._evaluate_with_timeout(expr, env, timeout)
                else:
                    result = self._evaluate_internal(expr, env)

                # Mark evaluation as complete
                self._stats._complete()

                # Call the completion callback if provided
                if on_complete is not None:
                    on_complete(result)

                return result
            except Exception:
                # Mark as complete even on exception so end_time is available
                self._stats._complete()
                raise
            finally:
                # Don't clear _root_expr so it remains accessible after evaluation
                pass

    def _evaluate_with_timeout(self, expr, env: dict, timeout: float):
        """Execute evaluation with a timeout using a background thread."""
        result = [None]
        exception = [None]

        def target():
            try:
                result[0] = self._evaluate_internal(expr, env)
            except Exception as e:
                exception[0] = e

        thread = threading.Thread(target=target)
        thread.start()
        thread.join(timeout)

        if thread.is_alive():
            # Timeout - interrupt the evaluation and wait for thread to finish
            self.interrupt()
            thread.join(timeout=1.0)  # Give it a second to respond to interrupt
            self.reset_interrupt()
            raise EvaluationTimeout(f"Evaluation exceeded timeout of {timeout} seconds")

        if exception[0] is not None:
            raise exception[0]

        return result[0]

    def _evaluate_internal(self, expr, env: dict = None):
        """Internal evaluation without timeout handling."""
        self._check_interrupted()
        self._stats.increment_step()  # Count each evaluation step

        if env is None:
            env = {}
        if isinstance(expr, Symbol):
            if expr.value == "nil":
                return None
            if expr.value == "t":
                return True
            return self._lookup_symbol(expr.value, env)
        if not isinstance(expr, list):
            return expr
        if not expr:
            return []
        head = expr[0]
        if isinstance(head, Symbol):
            name = head.value
            if name in self.special_forms:
                return self.special_forms[name](expr[1:], env)
            if name in self.cfos_macros:
                macro_func = self.cfos_macros[name]
                new_expr = macro_func(*expr[1:])  # Unevaluated args for macros
                return self._evaluate_internal(new_expr, env)
            if name in self.user_macros:
                # Syntactic substitution: substitute args into macro body template
                macro_def = self.user_macros[name]
                params = macro_def["params"]
                body = macro_def["body"]
                macro_args = expr[1:]
                # Build substitution map: param symbol -> unevaluated arg
                subst_map = {}
                for i, param in enumerate(params):
                    param_name = param.value if isinstance(param, Symbol) else param
                    if i < len(macro_args):
                        subst_map[param_name] = macro_args[i]
                    else:
                        subst_map[param_name] = Symbol("nil")
                # Return substituted code (not evaluated)
                return self._substitute(body, subst_map)
            if name in self.built_in_callbacks or name in self.cfos_callbacks:
                func = self.built_in_callbacks.get(name) or self.cfos_callbacks[name]
                args = [self._evaluate_internal(arg, env) for arg in expr[1:]]
                return func(*args)
            # Check if name is a callable in env (user-defined function)
            try:
                func = self._lookup_symbol(name, env)
                if callable(func):
                    args = [self._evaluate_internal(arg, env) for arg in expr[1:]]
                    return func(*args)
            except NameError:
                pass
        # Unevaluated list or invalid head
        raise ValueError(f"Invalid expression head: {head}")

    # _lookup_symbol() and _substitute() are inherited from SymbolLookupMixin

    def _load_s_expr_functions(self, sources: dict) -> dict:
        env = {}  # Global variables if needed
        funcs = {}
        for name, source in sources.items():
            parsed = self.parse(source)
            funcs[name] = self.evaluate(parsed, env)
        return funcs

    def wrap_to_py(self, obj):
        """
        Wrap DSL-returned classes or instances for Pythonic dot notation access.
        Classes become creators returning wrapped instances; instances get dot access.
        """
        if callable(obj):  # Assume class creator

            def wrapped_creator(*args):
                dsl_inst = obj(*args)
                wrapped_cls = self._get_wrapped_class(dsl_inst["__class__"])
                return wrapped_cls(dsl_inst=dsl_inst)

            return wrapped_creator
        elif isinstance(obj, dict) and "__class__" in obj:
            wrapped_cls = self._get_wrapped_class(obj["__class__"])
            return wrapped_cls(dsl_inst=obj)
        else:
            return obj

    def _get_wrapped_class(self, dsl_cls_dict, cache={}):
        """Wrap DSL class dict to Python class with dot notation (internal)."""
        id_ = id(dsl_cls_dict)
        if id_ in cache:
            return cache[id_]
        super_dict = dsl_cls_dict.get("__super__")
        bases = (self._get_wrapped_class(super_dict),) if super_dict else (object,)
        methods = {}
        built_in_callbacks = self.built_in_callbacks  # Capture for closures
        for name, val in dsl_cls_dict.items():
            if callable(val) and name not in ["__super__"]:
                methods[name] = (
                    lambda v=val: lambda self, *args: v(self._dsl_inst, *args)
                )()

        def __init__(self, *args, dsl_inst=None):
            if dsl_inst is not None:
                object.__setattr__(self, "_dsl_inst", dsl_inst)
            else:
                inst = built_in_callbacks["dict"]()
                object.__setattr__(self, "_dsl_inst", inst)
                inst["__class__"] = dsl_cls_dict
                dsl_cls_dict["init"](inst, *args)

        methods["__init__"] = __init__

        def __getattr__(self, name):
            if name == "_dsl_inst":
                raise AttributeError(name)
            dsl_inst = object.__getattribute__(self, "_dsl_inst")
            if name in dsl_cls_dict and callable(dsl_cls_dict[name]):
                return lambda *args: dsl_cls_dict[name](dsl_inst, *args)
            return built_in_callbacks["get-attr"](dsl_inst, name)

        methods["__getattr__"] = __getattr__

        def __setattr__(self, name, val):
            if name == "_dsl_inst":
                object.__setattr__(self, name, val)
            else:
                dsl_inst = object.__getattribute__(self, "_dsl_inst")
                built_in_callbacks["set-attr"](dsl_inst, name, val)

        methods["__setattr__"] = __setattr__
        wrapped = type("WrappedDSLClass", bases, methods)
        wrapped._dsl_class_dict = dsl_cls_dict
        cache[id_] = wrapped
        return wrapped


class AsyncCFOSScriptEvaluator(ParserMixin, SymbolLookupMixin):
    """
    Async version of CFOSScriptEvaluator for concurrent script evaluation.

    Supports evaluating many scripts concurrently as async coroutines.
    Prepared for async I/O operations like file reading/writing and URL fetching.

    All evaluation methods are async and must be awaited:
    - await evaluator.evaluate(expr, env)
    - await evaluator.evaluate_script(script)

    Built-in callbacks can be either sync functions or async coroutines.
    When adding async I/O operations, register them as async functions.

    Supports interruption via interrupt() and timeouts via the timeout parameter.
    """

    def __init__(
        self,
        built_in_sources=None,
        cfos_callback_sources=None,
        cfos_macro_sources=None,
        special_forms=None,
        async_callbacks=None,
    ):
        """
        Initialize async evaluator.

        Args:
            built_in_sources: Dict of built-in function source code (sync)
            cfos_callback_sources: Dict of S-expression callback sources
            cfos_macro_sources: Dict of S-expression macro sources
            special_forms: Custom special forms dict
            async_callbacks: Dict of async callback functions for I/O operations
        """
        self.built_in_callbacks = load_restricted_functions(
            built_in_sources or BUILT_IN_SOURCES
        )
        self.async_callbacks = async_callbacks or {}  # For async I/O operations
        self.special_forms = special_forms or self._define_special_forms()
        self.cfos_callbacks = {}  # Will be loaded async
        self.cfos_macro_sources = cfos_macro_sources or {}
        self.cfos_callback_sources = cfos_callback_sources or {}
        self.user_macros = {}
        self._initialized = False
        self._interrupted = False
        self._paused = False
        self._pause_event = asyncio.Event()
        self._pause_event.set()  # Not paused initially
        self._lock = (
            asyncio.Lock()
        )  # For interrupt/pause state (unused currently but kept for consistency)
        self._eval_lock = asyncio.Lock()  # For serializing evaluate() calls
        self._root_expr = None  # Root expression for (root) special form
        self._stats = EvaluationStats()  # Evaluation statistics

    # === Statistics API ===

    def get_stats(self) -> EvaluationStats:
        """
        Get the evaluation statistics object.

        Returns:
            EvaluationStats object with thread-safe accessors for:
            - get_step_count(): Number of evaluation steps executed
            - get_start_time(): Unix timestamp when evaluation started
            - get_end_time(): Unix timestamp when evaluation completed (raises if not complete)
            - get_elapsed_time(): Elapsed time in seconds (works during and after evaluation)
            - is_complete(): Whether evaluation has completed
        """
        return self._stats

    def pause(self):
        """
        Pause the current evaluation from another coroutine or thread.

        This method is safe to call from any context.
        The evaluation will block at the next check point until resume() is called.
        """
        self._paused = True
        self._pause_event.clear()

    def resume(self):
        """
        Resume a paused evaluation.

        This method is safe to call from any context.
        """
        self._paused = False
        self._pause_event.set()

    def is_paused(self):
        """Check if the evaluator is currently paused."""
        return self._paused

    def interrupt(self):
        """
        Interrupt the current evaluation from another coroutine or thread.

        This method is safe to call from any context.
        The evaluation will raise EvaluationInterrupted at the next check point.
        """
        self._interrupted = True

    def reset_interrupt(self):
        """Reset the interrupt flag to allow new evaluations."""
        self._interrupted = False

    async def _check_interrupted(self):
        """Check if evaluation has been interrupted or paused."""
        if self._interrupted:
            raise EvaluationInterrupted("Evaluation was interrupted")
        # Wait if paused
        await self._pause_event.wait()
        # Yield control to allow other coroutines to run
        await asyncio.sleep(0)

    async def _async_init(self):
        """Async initialization for loading S-expression callbacks."""
        if not self._initialized:
            self.cfos_callbacks = await self._load_s_expr_functions(
                self.cfos_callback_sources
            )
            self.cfos_macros = await self._load_s_expr_functions(
                self.cfos_macro_sources
            )
            self._initialized = True

    def _define_special_forms(self):
        async def do_if(args, env):
            await self._check_interrupted()
            if await self._evaluate_internal(args[0], env):
                return await self._evaluate_internal(args[1], env)
            elif len(args) > 2:
                return await self._evaluate_internal(args[2], env)
            return None

        async def do_begin(args, env):
            if not args:
                return None
            res = None
            for a in args:
                await self._check_interrupted()
                res = await self._evaluate_internal(a, env)
            return res

        async def do_while(args, env):
            while await self._evaluate_internal(args[0], env):
                await self._check_interrupted()
                await self._evaluate_internal(args[1], env)
            return None

        async def do_for(args, env):
            for env[args[0].value] in await self._evaluate_internal(args[1], env):
                await self._check_interrupted()
                await self._evaluate_internal(args[2], env)
            return None

        async def do_set(args, env):
            name = args[0].value
            value = await self._evaluate_internal(args[1], env)
            env[name] = value
            return value

        async def do_quote(args, env):
            return args[0]

        async def do_lambda(args, env):
            # Create async closure
            async def closure(*c_args, closure_env=env):
                local_env = {"__outer__": closure_env}
                param_list = args[0]
                if isinstance(param_list, Symbol) and param_list.value == "nil":
                    param_list = []
                if len(param_list) > 0:
                    if param_list[0].value == "&rest":
                        local_env[param_list[1].value] = list(c_args)
                    else:
                        if len(c_args) != len(param_list):
                            raise TypeError("Arg mismatch")
                        local_env.update(zip([a.value for a in param_list], c_args))
                else:
                    if len(c_args) != 0:
                        raise TypeError("Arg mismatch")
                try:
                    res = None
                    for b in args[1:]:
                        await self._check_interrupted()
                        res = await self._evaluate_internal(b, local_env)
                    return res
                except ReturnException as e:
                    return e.value

            return closure

        async def do_return(args, env):
            raise ReturnException(await self._evaluate_internal(args[0], env))

        async def do_let(args, env):
            local_env = {"__outer__": env}
            for b in args[0]:
                local_env[b[0].value] = await self._evaluate_internal(b[1], local_env)
            return await do_begin(args[1:], local_env)

        async def do_super(args, env):
            method_name = args[1].value if isinstance(args[1], Symbol) else args[1]
            obj = await self._evaluate_internal(args[0], env)
            evaled_args = [await self._evaluate_internal(a, env) for a in args[2:]]
            return self.built_in_callbacks["send"](
                obj, method_name, *evaled_args, super=True
            )

        async def do_defun(args, env):
            name = args[0].value
            params = args[1]
            body = args[2:]
            lambda_expr = [Symbol("lambda"), params] + list(body)
            func = await self._evaluate_internal(lambda_expr, env)
            env[name] = func
            return func

        async def do_defclass(args, env):
            name = args[0].value
            rest = args[1:]

            super_cls_dict = None
            methods_start = 0
            if rest and isinstance(rest[0], Symbol):
                super_constructor = self._lookup_symbol(rest[0].value, env)
                super_cls_dict = getattr(super_constructor, "_cls_dict", None)
                methods_start = 1
            elif (
                rest
                and isinstance(rest[0], list)
                and rest[0]
                and isinstance(rest[0][0], Symbol)
            ):
                first = rest[0]
                if len(first) == 1 and isinstance(first[0], Symbol):
                    super_constructor = self._lookup_symbol(first[0].value, env)
                    super_cls_dict = getattr(super_constructor, "_cls_dict", None)
                    methods_start = 1

            methods = rest[methods_start:]

            cls = self.built_in_callbacks["dict"]()
            if super_cls_dict is not None:
                self.built_in_callbacks["set-attr"](cls, "__super__", super_cls_dict)

            if "init" not in [m[0].value for m in methods if isinstance(m, list) and m]:

                async def default_init(
                    self_inst, *init_args, super_cls_dict=super_cls_dict
                ):
                    if super_cls_dict:
                        super_init = self.built_in_callbacks["get-attr"](
                            super_cls_dict, "init"
                        )
                        result = super_init(self_inst, *init_args)
                        if hasattr(result, "__await__"):
                            await result
                    return self_inst

                self.built_in_callbacks["set-attr"](cls, "init", default_init)

            if "finalize" not in [
                m[0].value for m in methods if isinstance(m, list) and m
            ]:

                async def default_finalize(self_inst, super_cls_dict=super_cls_dict):
                    if super_cls_dict:
                        super_fin = self.built_in_callbacks["get-attr"](
                            super_cls_dict, "finalize"
                        )
                        result = super_fin(self_inst)
                        if hasattr(result, "__await__"):
                            await result
                    return None

                self.built_in_callbacks["set-attr"](cls, "finalize", default_finalize)

            for method in methods:
                if isinstance(method, list) and method:
                    method_name = method[0].value
                    method_params = method[1]
                    method_body = method[2:]
                    lambda_expr = [Symbol("lambda"), method_params] + list(method_body)
                    method_func = await self._evaluate_internal(lambda_expr, env)
                    self.built_in_callbacks["set-attr"](cls, method_name, method_func)

            async def constructor(*init_args, cls_ref=cls):
                self_inst = self.built_in_callbacks["dict"]()
                self.built_in_callbacks["set-attr"](self_inst, "__class__", cls_ref)
                init_func = self.built_in_callbacks["get-attr"](cls_ref, "init")
                result = init_func(self_inst, *init_args)
                if hasattr(result, "__await__"):
                    await result
                return self_inst

            constructor._cls_dict = cls
            env[name] = constructor
            return constructor

        async def do_defmacro(args, env):
            name = args[0].value
            params = args[1]
            if isinstance(params, Symbol) and params.value == "nil":
                params = []
            body = args[2] if len(args) == 3 else [Symbol("begin")] + list(args[2:])
            self.user_macros[name] = {"params": params, "body": body}
            return Symbol(name)

        async def do_eval(args, env):
            expr = await self._evaluate_internal(args[0], env)
            return await self._evaluate_internal(expr, env)

        async def do_await(args, env):
            """(await expr) - await an async expression or coroutine."""
            result = await self._evaluate_internal(args[0], env)
            if hasattr(result, "__await__"):
                return await result
            return result

        async def do_root(args, env):
            # (root) - return the root expression passed to the evaluator
            return self._root_expr

        return {
            "if": lambda args, env: do_if(args, env),
            "begin": lambda args, env: do_begin(args, env),
            "while": lambda args, env: do_while(args, env),
            "for": lambda args, env: do_for(args, env),
            "set": lambda args, env: do_set(args, env),
            "quote": lambda args, env: do_quote(args, env),
            "lambda": lambda args, env: do_lambda(args, env),
            "return": lambda args, env: do_return(args, env),
            "let": lambda args, env: do_let(args, env),
            "super": lambda args, env: do_super(args, env),
            "defun": lambda args, env: do_defun(args, env),
            "defclass": lambda args, env: do_defclass(args, env),
            "defmacro": lambda args, env: do_defmacro(args, env),
            "eval": lambda args, env: do_eval(args, env),
            "await": lambda args, env: do_await(args, env),
            "root": lambda args, env: do_root(args, env),
        }

    # parse() method is inherited from ParserMixin

    async def evaluate(
        self, expr, env: dict = None, timeout: float = None, on_complete=None
    ):
        """
        Async recursive evaluation of an S-expression.

        This method is coroutine-safe - only one evaluation can run at a time
        per evaluator instance. Concurrent calls will await until the previous
        evaluation completes.

        Args:
            expr: The S-expression to evaluate
            env: The environment dict (defaults to empty)
            timeout: Optional timeout in seconds. If exceeded, raises EvaluationTimeout.
            on_complete: Optional callback function that takes a single argument (the result).
                         Can be a sync function or async coroutine.
                         Called when evaluation completes successfully.

        Returns:
            The result of evaluation

        Raises:
            EvaluationTimeout: If timeout is exceeded
            EvaluationInterrupted: If interrupt() was called during evaluation
        """
        async with self._eval_lock:
            await self._async_init()

            # Store root expression for (root) special form
            self._root_expr = expr
            # Reset and start statistics tracking
            self._stats._start()

            try:
                if timeout is not None:
                    try:
                        result = await asyncio.wait_for(
                            self._evaluate_internal(expr, env), timeout=timeout
                        )
                    except asyncio.TimeoutError:
                        raise EvaluationTimeout(
                            f"Evaluation exceeded timeout of {timeout} seconds"
                        )
                else:
                    result = await self._evaluate_internal(expr, env)

                # Mark evaluation as complete
                self._stats._complete()

                # Call the completion callback if provided
                if on_complete is not None:
                    callback_result = on_complete(result)
                    if hasattr(callback_result, "__await__"):
                        await callback_result

                return result
            except Exception:
                # Mark as complete even on exception so end_time is available
                self._stats._complete()
                raise

    async def _evaluate_internal(self, expr, env: dict = None):
        """Internal async evaluation without timeout handling."""
        await self._check_interrupted()
        self._stats.increment_step()  # Count each evaluation step

        if env is None:
            env = {}
        if isinstance(expr, Symbol):
            if expr.value == "nil":
                return None
            if expr.value == "t":
                return True
            return self._lookup_symbol(expr.value, env)
        if not isinstance(expr, list):
            return expr
        if not expr:
            return []
        head = expr[0]
        if isinstance(head, Symbol):
            name = head.value
            if name in self.special_forms:
                return await self.special_forms[name](expr[1:], env)
            if name in self.cfos_macros:
                macro_func = self.cfos_macros[name]
                result = macro_func(*expr[1:])
                if hasattr(result, "__await__"):
                    result = await result
                return await self._evaluate_internal(result, env)
            if name in self.user_macros:
                macro_def = self.user_macros[name]
                params = macro_def["params"]
                body = macro_def["body"]
                macro_args = expr[1:]
                subst_map = {}
                for i, param in enumerate(params):
                    param_name = param.value if isinstance(param, Symbol) else param
                    if i < len(macro_args):
                        subst_map[param_name] = macro_args[i]
                    else:
                        subst_map[param_name] = Symbol("nil")
                return self._substitute(body, subst_map)

            # Check async callbacks first (for I/O operations)
            if name in self.async_callbacks:
                func = self.async_callbacks[name]
                args = [await self._evaluate_internal(arg, env) for arg in expr[1:]]
                return await func(*args)

            if name in self.built_in_callbacks or name in self.cfos_callbacks:
                func = self.built_in_callbacks.get(name) or self.cfos_callbacks[name]
                args = [await self._evaluate_internal(arg, env) for arg in expr[1:]]
                result = func(*args)
                if hasattr(result, "__await__"):
                    return await result
                return result

            try:
                func = self._lookup_symbol(name, env)
                if callable(func):
                    args = [await self._evaluate_internal(arg, env) for arg in expr[1:]]
                    result = func(*args)
                    if hasattr(result, "__await__"):
                        return await result
                    return result
            except NameError:
                pass
        raise ValueError(f"Invalid expression head: {head}")

    async def evaluate_script(
        self, script: str, env: dict = None, timeout: float = None, on_complete=None
    ):
        """Convenience method to parse and evaluate a script string."""
        expr = self.parse(script)
        return await self.evaluate(expr, env, timeout=timeout, on_complete=on_complete)

    # _lookup_symbol() and _substitute() are inherited from SymbolLookupMixin

    async def _load_s_expr_functions(self, sources: dict) -> dict:
        """Async load S-expression functions."""
        env = {}
        funcs = {}
        for name, source in sources.items():
            parsed = self.parse(source)
            funcs[name] = await self.evaluate(parsed, env)
        return funcs

    def wrap_to_py(self, obj):
        """
        Wrap DSL-returned classes or instances for Pythonic dot notation access.
        Classes become creators returning wrapped instances; instances get dot access.

        Note: In the async version, wrapped methods return coroutines that must be awaited.
        """
        if callable(obj):  # Assume class creator

            async def wrapped_creator(*args):
                result = obj(*args)
                if hasattr(result, "__await__"):
                    dsl_inst = await result
                else:
                    dsl_inst = result
                wrapped_cls = self._get_wrapped_class(dsl_inst["__class__"])
                return wrapped_cls(dsl_inst=dsl_inst)

            return wrapped_creator
        elif isinstance(obj, dict) and "__class__" in obj:
            wrapped_cls = self._get_wrapped_class(obj["__class__"])
            return wrapped_cls(dsl_inst=obj)
        else:
            return obj

    def _get_wrapped_class(self, dsl_cls_dict, cache={}):
        """Wrap DSL class dict to Python class with dot notation (internal)."""
        id_ = id(dsl_cls_dict)
        if id_ in cache:
            return cache[id_]
        super_dict = dsl_cls_dict.get("__super__")
        bases = (self._get_wrapped_class(super_dict),) if super_dict else (object,)
        methods = {}
        built_in_callbacks = self.built_in_callbacks  # Capture for closures

        # Wrap methods - they may be async, so we create async wrappers
        for name, val in dsl_cls_dict.items():
            if callable(val) and name not in ["__super__"]:

                def make_method(v=val):
                    async def method(self, *args):
                        result = v(self._dsl_inst, *args)
                        if hasattr(result, "__await__"):
                            return await result
                        return result

                    return method

                methods[name] = make_method(val)

        def __init__(self, *args, dsl_inst=None):
            if dsl_inst is not None:
                object.__setattr__(self, "_dsl_inst", dsl_inst)
            else:
                inst = built_in_callbacks["dict"]()
                object.__setattr__(self, "_dsl_inst", inst)
                inst["__class__"] = dsl_cls_dict
                # Note: In async version, init should be called separately with await
                # This branch is for wrapping existing instances
                raise TypeError(
                    "Async wrapped classes must be instantiated via the async constructor"
                )

        methods["__init__"] = __init__

        def __getattr__(self, name):
            if name == "_dsl_inst":
                raise AttributeError(name)
            dsl_inst = object.__getattribute__(self, "_dsl_inst")
            if name in dsl_cls_dict and callable(dsl_cls_dict[name]):

                async def async_method(*args, method_func=dsl_cls_dict[name]):
                    result = method_func(dsl_inst, *args)
                    if hasattr(result, "__await__"):
                        return await result
                    return result

                return async_method
            return built_in_callbacks["get-attr"](dsl_inst, name)

        methods["__getattr__"] = __getattr__

        def __setattr__(self, name, val):
            if name == "_dsl_inst":
                object.__setattr__(self, name, val)
            else:
                dsl_inst = object.__getattribute__(self, "_dsl_inst")
                built_in_callbacks["set-attr"](dsl_inst, name, val)

        methods["__setattr__"] = __setattr__

        wrapped = type("WrappedDSLClass", bases, methods)
        wrapped._dsl_class_dict = dsl_cls_dict
        cache[id_] = wrapped
        return wrapped


# =============================================================================
# Stackless Evaluators - Serializable State for Pause/Resume Across Machines
# =============================================================================


@dataclass
class Closure:
    """
    Serializable representation of a lambda/function closure.

    Unlike Python closures, this captures the environment as data that can be
    serialized and restored on a different machine.
    """

    params: List  # Parameter list (list of Symbol objects or '&rest' form)
    body: List  # Body expressions
    env_snapshot: Dict = field(
        default_factory=dict
    )  # Captured environment at definition time

    def to_dict(self) -> dict:
        """Convert to a serializable dictionary."""
        return {
            "__closure__": True,
            "params": _serialize_expr(self.params),
            "body": _serialize_expr(self.body),
            "env_snapshot": _serialize_env(self.env_snapshot),
        }

    @staticmethod
    def from_dict(data: dict) -> "Closure":
        """Reconstruct from a serialized dictionary."""
        return Closure(
            params=_deserialize_expr(data["params"]),
            body=_deserialize_expr(data["body"]),
            env_snapshot=_deserialize_env(data["env_snapshot"]),
        )


@dataclass
class EvalFrame:
    """
    A single evaluation frame on the explicit stack.

    Represents the state of evaluating a single expression, including where
    we are in the evaluation process and any intermediate results.
    """

    expr: Any  # The expression being evaluated
    env: Dict  # The environment for this frame
    phase: str = "init"  # Current evaluation phase
    index: int = 0  # Current index for list traversal
    results: List = field(default_factory=list)  # Accumulated sub-results
    extra: Dict = field(default_factory=dict)  # Extra state for complex forms

    def to_dict(self, env_registry: dict = None) -> dict:
        """Convert to a serializable dictionary.

        Args:
            env_registry: Optional registry for tracking env dict sharing.
                         Maps id(env) -> (env_id, serialized_env)
        """
        if env_registry is None:
            env_registry = {}

        return {
            "expr": _serialize_expr(self.expr),
            "env": _serialize_env_with_sharing(self.env, env_registry),
            "phase": self.phase,
            "index": self.index,
            "results": _serialize_expr_with_sharing(self.results, env_registry),
            "extra": _serialize_extra_with_sharing(self.extra, env_registry),
        }

    @staticmethod
    def from_dict(data: dict, env_registry: dict = None) -> "EvalFrame":
        """Reconstruct from a serialized dictionary.

        Args:
            env_registry: Optional registry for restoring env dict sharing.
                         Maps env_id -> deserialized_env
        """
        if env_registry is None:
            env_registry = {}

        return EvalFrame(
            expr=_deserialize_expr(data["expr"]),
            env=_deserialize_env_with_sharing(data["env"], env_registry),
            phase=data["phase"],
            index=data["index"],
            results=_deserialize_expr_with_sharing(data["results"], env_registry),
            extra=_deserialize_extra_with_sharing(data["extra"], env_registry),
        )


@dataclass
class EvaluatorState:
    """
    Complete serializable state of a stackless evaluation.

    This can be paused, serialized to JSON, stored, transmitted to another
    machine, deserialized, and resumed from exactly where it left off.

    Includes evaluation statistics that can be accessed thread-safely.
    """

    stack: List[EvalFrame] = field(default_factory=list)  # Evaluation stack
    result: Any = None  # Final result when done
    done: bool = False  # Whether evaluation is complete
    root_expr: Any = None  # The original root expression
    global_env: Dict = field(default_factory=dict)  # Global variables
    user_macros: Dict = field(default_factory=dict)  # User-defined macros
    stats: EvaluationStats = field(
        default_factory=EvaluationStats
    )  # Evaluation statistics
    _lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )  # Thread-safe access

    def is_done(self) -> bool:
        """Thread-safe check if evaluation is complete."""
        with self._lock:
            return self.done

    def get_result(self) -> Any:
        """Thread-safe access to the result."""
        with self._lock:
            return self.result

    def mark_done(self, result: Any = None):
        """Thread-safe marking of evaluation as complete."""
        with self._lock:
            self.done = True
            if result is not None:
                self.result = result

    def get_stats(self) -> EvaluationStats:
        """
        Get the evaluation statistics object.

        The EvaluationStats object has its own thread-safe accessors:
        - get_step_count(): Number of evaluation steps executed
        - get_start_time(): Unix timestamp when evaluation started
        - get_end_time(): Unix timestamp when evaluation completed (raises if not complete)
        - get_elapsed_time(): Elapsed time in seconds (works during and after evaluation)
        - is_complete(): Whether evaluation has completed
        """
        return self.stats

    def to_dict(self) -> dict:
        """Serialize the entire evaluator state to a dictionary.

        Uses a shared env registry to preserve environment sharing relationships.
        """
        env_registry = {}  # id(env) -> (env_id, serialized_env)

        return {
            "stack": [f.to_dict(env_registry) for f in self.stack],
            "result": _serialize_expr(self.result),
            "done": self.done,
            "root_expr": _serialize_expr(self.root_expr),
            "global_env": _serialize_env_with_sharing(self.global_env, env_registry),
            "user_macros": {
                name: {
                    "params": _serialize_expr(m["params"]),
                    "body": _serialize_expr(m["body"]),
                }
                for name, m in self.user_macros.items()
            },
            "stats": self.stats.to_dict(),
        }

    def to_json(self) -> str:
        """Serialize to JSON string."""
        return json.dumps(self.to_dict())

    @staticmethod
    def from_dict(data: dict) -> "EvaluatorState":
        """Reconstruct from a serialized dictionary.

        Uses a shared env registry to restore environment sharing relationships.
        """
        env_registry = {}  # env_id -> deserialized_env

        # Deserialize stack first, as it contains the env definitions
        stack = [EvalFrame.from_dict(f, env_registry) for f in data["stack"]]
        # Then global_env, which may reference envs from the stack
        global_env = _deserialize_env_with_sharing(data["global_env"], env_registry)

        # Link environments properly after deserialization
        # Frames that originally shared the global env need to share it again
        # We do this by checking if a frame's env has no __outer__ (top-level)
        # or if it matches the serialized global_env
        for frame in stack:
            if "__outer__" not in frame.env:
                # This is a top-level frame - merge its env into global_env
                # and make it point to global_env
                for key, value in frame.env.items():
                    global_env[key] = value
                frame.env = global_env
            else:
                # Check if the env chain eventually leads to global
                # For now, ensure at least the globals are accessible
                current = frame.env
                while current is not None:
                    outer = current.get("__outer__")
                    if outer is None:
                        # This is the root of this env chain - merge globals
                        for key, value in global_env.items():
                            if key not in current:
                                current[key] = value
                        break
                    current = outer

        return EvaluatorState(
            stack=stack,
            result=_deserialize_expr(data["result"]),
            done=data["done"],
            root_expr=_deserialize_expr(data["root_expr"]),
            global_env=global_env,
            user_macros={
                name: {
                    "params": _deserialize_expr(m["params"]),
                    "body": _deserialize_expr(m["body"]),
                }
                for name, m in data["user_macros"].items()
            },
            stats=EvaluationStats.from_dict(data.get("stats", {})),
        )

    @staticmethod
    def from_json(json_str: str) -> "EvaluatorState":
        """Deserialize from JSON string."""
        return EvaluatorState.from_dict(json.loads(json_str))


def _serialize_expr(expr) -> Any:
    """Serialize an expression to a JSON-compatible format."""
    if isinstance(expr, Symbol):
        return {"__symbol__": expr.value}
    elif isinstance(expr, Closure):
        return expr.to_dict()
    elif isinstance(expr, list):
        return [_serialize_expr(item) for item in expr]
    elif isinstance(expr, dict):
        # Check for DSL class/instance
        if "__class__" in expr:
            return {
                "__dsl_instance__": True,
                "data": {k: _serialize_expr(v) for k, v in expr.items()},
            }
        return {k: _serialize_expr(v) for k, v in expr.items()}
    elif expr is None or isinstance(expr, (int, float, str, bool)):
        return expr
    else:
        # For non-serializable objects, store a placeholder
        return {"__unserializable__": str(type(expr).__name__)}


def _serialize_expr_with_sharing(expr, registry: dict) -> Any:
    """Serialize an expression, tracking mutable object sharing.

    Args:
        expr: The expression to serialize
        registry: Maps id(obj) -> (obj_id, serialized) for tracking sharing

    Returns:
        Serialized expression with sharing markers for mutable objects
    """
    if isinstance(expr, Symbol):
        return {"__symbol__": expr.value}
    elif isinstance(expr, Closure):
        # Closures are immutable dataclasses, serialize normally
        return expr.to_dict()
    elif isinstance(expr, list):
        # Lists are mutable - track sharing
        obj_id = id(expr)
        if obj_id in registry:
            # Already serialized - return a reference
            return {"__list_ref__": registry[obj_id][0]}

        # Assign new ID and register before recursing (for cycles)
        new_id = len(registry)
        registry[obj_id] = (new_id, None)  # Placeholder

        serialized = {
            "__list_id__": new_id,
            "items": [_serialize_expr_with_sharing(item, registry) for item in expr],
        }
        registry[obj_id] = (new_id, serialized)
        return serialized
    elif isinstance(expr, dict):
        # Check for DSL class/instance
        if "__class__" in expr:
            # DSL instances are mutable dicts - track sharing
            obj_id = id(expr)
            if obj_id in registry:
                return {"__dict_ref__": registry[obj_id][0]}

            new_id = len(registry)
            registry[obj_id] = (new_id, None)

            serialized = {
                "__dsl_instance__": True,
                "__dict_id__": new_id,
                "data": {
                    k: _serialize_expr_with_sharing(v, registry)
                    for k, v in expr.items()
                },
            }
            registry[obj_id] = (new_id, serialized)
            return serialized

        # Regular dicts - also track sharing
        obj_id = id(expr)
        if obj_id in registry:
            return {"__dict_ref__": registry[obj_id][0]}

        new_id = len(registry)
        registry[obj_id] = (new_id, None)

        serialized = {
            "__dict_id__": new_id,
            "data": {
                k: _serialize_expr_with_sharing(v, registry) for k, v in expr.items()
            },
        }
        registry[obj_id] = (new_id, serialized)
        return serialized
    elif expr is None or isinstance(expr, (int, float, str, bool)):
        return expr
    else:
        # For non-serializable objects, store a placeholder
        return {"__unserializable__": str(type(expr).__name__)}


def _deserialize_expr_with_sharing(data, registry: dict) -> Any:
    """Deserialize an expression, restoring mutable object sharing.

    Args:
        data: The serialized data
        registry: Maps obj_id -> deserialized_obj for restoring sharing

    Returns:
        Deserialized expression with sharing restored
    """
    if isinstance(data, dict):
        if "__symbol__" in data:
            return Symbol(data["__symbol__"])
        elif "__closure__" in data:
            return Closure.from_dict(data)
        elif "__list_ref__" in data:
            # Reference to an already-deserialized list
            obj_id = data["__list_ref__"]
            if obj_id in registry:
                return registry[obj_id]
            raise ValueError(f"Unknown list reference: {obj_id}")
        elif "__list_id__" in data:
            # New list with ID
            obj_id = data["__list_id__"]
            result = []
            registry[obj_id] = result  # Register before recursing
            for item in data["items"]:
                result.append(_deserialize_expr_with_sharing(item, registry))
            return result
        elif "__dict_ref__" in data:
            # Reference to an already-deserialized dict
            obj_id = data["__dict_ref__"]
            if obj_id in registry:
                return registry[obj_id]
            raise ValueError(f"Unknown dict reference: {obj_id}")
        elif "__dsl_instance__" in data:
            # DSL instance dict with ID
            obj_id = data.get("__dict_id__")
            if obj_id is not None:
                result = {}
                registry[obj_id] = result
                for k, v in data["data"].items():
                    result[k] = _deserialize_expr_with_sharing(v, registry)
                return result
            else:
                # Old format without ID
                return {
                    k: _deserialize_expr_with_sharing(v, registry)
                    for k, v in data["data"].items()
                }
        elif "__dict_id__" in data:
            # Regular dict with ID
            obj_id = data["__dict_id__"]
            result = {}
            registry[obj_id] = result
            for k, v in data["data"].items():
                result[k] = _deserialize_expr_with_sharing(v, registry)
            return result
        elif "__unserializable__" in data:
            return None  # Lost non-serializable value
        else:
            # Old format dict without sharing markers
            return {
                k: _deserialize_expr_with_sharing(v, registry) for k, v in data.items()
            }
    elif isinstance(data, list):
        # Old format list without sharing markers
        return [_deserialize_expr_with_sharing(item, registry) for item in data]
    else:
        return data


def _deserialize_expr(data) -> Any:
    """Deserialize an expression from JSON format."""
    if isinstance(data, dict):
        if "__symbol__" in data:
            return Symbol(data["__symbol__"])
        elif "__closure__" in data:
            return Closure.from_dict(data)
        elif "__dsl_instance__" in data:
            return {k: _deserialize_expr(v) for k, v in data["data"].items()}
        elif "__unserializable__" in data:
            return None  # Lost non-serializable value
        else:
            return {k: _deserialize_expr(v) for k, v in data.items()}
    elif isinstance(data, list):
        return [_deserialize_expr(item) for item in data]
    else:
        return data


def _serialize_env(env: dict) -> dict:
    """Serialize an environment dict, handling __outer__ chains."""
    if env is None:
        return None
    result = {}
    for key, value in env.items():
        if key == "__outer__":
            result["__outer__"] = _serialize_env(value)
        else:
            result[key] = _serialize_expr(value)
    return result


def _deserialize_env(data) -> dict:
    """Deserialize an environment dict."""
    if data is None:
        return None
    result = {}
    for key, value in data.items():
        if key == "__outer__":
            result["__outer__"] = _deserialize_env(value)
        else:
            result[key] = _deserialize_expr(value)
    return result


def _serialize_env_with_sharing(env: dict, registry: dict) -> dict:
    """Serialize an environment dict, tracking sharing via registry.

    Args:
        env: The environment dict to serialize
        registry: Maps id(obj) -> (obj_id, serialized) for tracking sharing

    Returns:
        Either a reference dict {'__env_ref__': env_id} if already serialized,
        or a full serialization with {'__env_id__': env_id, ...}
    """
    if env is None:
        return None

    env_id = id(env)
    if env_id in registry:
        # Already serialized - return a reference
        return {"__env_ref__": registry[env_id][0]}

    # Assign a new ID
    new_id = len(registry)

    # Serialize the content
    result = {"__env_id__": new_id}

    # Register before recursing to handle cycles
    registry[env_id] = (new_id, result)

    for key, value in env.items():
        if key == "__outer__":
            result["__outer__"] = _serialize_env_with_sharing(value, registry)
        else:
            # Use sharing-aware expression serialization for values
            result[key] = _serialize_expr_with_sharing(value, registry)

    return result


def _deserialize_env_with_sharing(data, registry: dict) -> dict:
    """Deserialize an environment dict, restoring sharing via registry.

    Args:
        data: The serialized environment data
        registry: Maps obj_id -> deserialized_obj for restoring sharing

    Returns:
        The deserialized environment dict
    """
    if data is None:
        return None

    # Check if this is a reference to an already-deserialized env
    if "__env_ref__" in data:
        env_id = data["__env_ref__"]
        if env_id in registry:
            return registry[env_id]
        else:
            raise ValueError(f"Unknown env reference: {env_id}")

    # Check if this has an env_id (new-style serialization)
    if "__env_id__" in data:
        env_id = data["__env_id__"]

        # Create the env dict first and register it before recursing
        result = {}
        registry[env_id] = result

        for key, value in data.items():
            if key == "__env_id__":
                continue
            elif key == "__outer__":
                result["__outer__"] = _deserialize_env_with_sharing(value, registry)
            else:
                # Use sharing-aware expression deserialization
                result[key] = _deserialize_expr_with_sharing(value, registry)

        return result

    # Old-style serialization (no env_id) - fall back to simple deserialization
    result = {}
    for key, value in data.items():
        if key == "__outer__":
            result["__outer__"] = _deserialize_env_with_sharing(value, registry)
        else:
            result[key] = _deserialize_expr_with_sharing(value, registry)
    return result


def _serialize_extra_with_sharing(extra: dict, registry: dict) -> dict:
    """Serialize the extra dict, handling local_env and other values with sharing."""
    result = {}
    for key, value in extra.items():
        if key == "local_env" and isinstance(value, dict):
            # This is an environment dict - use sharing-aware serialization
            result[key] = _serialize_env_with_sharing(value, registry)
        else:
            # Use sharing-aware expression serialization for other values
            result[key] = _serialize_expr_with_sharing(value, registry)
    return result


def _deserialize_extra_with_sharing(extra: dict, registry: dict) -> dict:
    """Deserialize the extra dict, handling local_env and other values with sharing."""
    result = {}
    for key, value in extra.items():
        if key == "local_env" and isinstance(value, dict):
            # This is an environment dict - use sharing-aware deserialization
            result[key] = _deserialize_env_with_sharing(value, registry)
        else:
            # Use sharing-aware expression deserialization
            result[key] = _deserialize_expr_with_sharing(value, registry)
    return result


class StacklessCFOSScriptEvaluator(ParserMixin, SymbolLookupMixin):
    """
    Stackless (non-recursive) DSL evaluator with serializable state.

    Unlike the recursive CFOSScriptEvaluator, this evaluator uses an explicit
    evaluation stack that can be paused, serialized, and resumed on a different
    machine.

    Key Features:
    - Stackless evaluation using explicit stack frames
    - Full state serialization via get_state()/set_state()
    - JSON serialization for persistence/transmission
    - Pause/resume across process or machine boundaries
    - Thread-safe interrupt and pause mechanisms

    Usage:
        evaluator = StacklessCFOSScriptEvaluator()
        state = evaluator.create_state('(+ 1 2 3)')

        # Run until done or paused
        while not state.done:
            evaluator.step(state)

        # Or run with step limit for cooperative scheduling
        evaluator.run(state, max_steps=100)

        # Serialize and resume later
        json_state = state.to_json()
        # ... save to file, send over network, etc. ...
        restored_state = EvaluatorState.from_json(json_state)
        evaluator.run(restored_state)
    """

    def __init__(
        self, built_in_sources=None, cfos_callback_sources=None, cfos_macro_sources=None
    ):
        """
        Initialize the stackless evaluator.

        Args:
            built_in_sources: Dict of built-in function source code
            cfos_callback_sources: Dict of S-expression callback sources
            cfos_macro_sources: Dict of S-expression macro sources (pre-defined)
        """
        self.built_in_callbacks = load_restricted_functions(
            built_in_sources or BUILT_IN_SOURCES
        )
        self.cfos_callbacks = {}
        self.cfos_macros = {}
        self._interrupted = False
        self._paused = False
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._lock = threading.Lock()  # For interrupt/pause state
        self._eval_lock = threading.RLock()  # For serializing evaluate() calls
        self._current_state = None  # Track current state for stats access

    # === Statistics API ===

    def get_stats(self) -> EvaluationStats:
        """
        Get the evaluation statistics from the current or most recent state.

        For stackless evaluators, stats are stored in the EvaluatorState.
        This method provides convenient access to the stats of the currently
        running or most recently run state.

        Returns:
            EvaluationStats object, or None if no state has been run yet.
        """
        if self._current_state is not None:
            return self._current_state.get_stats()
        return None

    def pause(self):
        """Pause evaluation from another thread."""
        with self._lock:
            self._paused = True
            self._pause_event.clear()

    def resume(self):
        """Resume a paused evaluation."""
        with self._lock:
            self._paused = False
            self._pause_event.set()

    def is_paused(self) -> bool:
        """Check if evaluator is paused."""
        with self._lock:
            return self._paused

    def interrupt(self):
        """Interrupt evaluation from another thread."""
        with self._lock:
            self._interrupted = True

    def reset_interrupt(self):
        """Reset the interrupt flag."""
        with self._lock:
            self._interrupted = False

    def _check_interrupted(self):
        """Check for interrupt or pause, wait if paused."""
        with self._lock:
            if self._interrupted:
                raise EvaluationInterrupted("Evaluation was interrupted")
        self._pause_event.wait()

    # parse() method is inherited from ParserMixin

    def create_state(self, script_or_expr, env: dict = None) -> EvaluatorState:
        """
        Create a new evaluation state for a script or expression.

        Args:
            script_or_expr: Either a script string or a parsed expression
            env: Initial environment (optional)

        Returns:
            A new EvaluatorState ready to be run
        """
        if isinstance(script_or_expr, str):
            expr = self.parse(script_or_expr)
        else:
            expr = script_or_expr

        global_env = env.copy() if env else {}

        state = EvaluatorState(
            stack=[EvalFrame(expr=expr, env=global_env)],
            root_expr=expr,
            global_env=global_env,
        )
        return state

    def step(self, state: EvaluatorState) -> bool:
        """
        Execute a single evaluation step.

        Args:
            state: The evaluation state to step

        Returns:
            True if evaluation is complete, False otherwise
        """
        self._check_interrupted()

        if state.done or not state.stack:
            state.done = True
            return True

        # Increment step counter
        state.stats.increment_step()

        frame = state.stack[-1]

        # Dispatch based on expression type and phase
        if frame.phase == "init":
            self._step_init(state, frame)
        elif frame.phase == "eval_args":
            self._step_eval_args(state, frame)
        elif frame.phase == "apply":
            self._step_apply(state, frame)
        elif frame.phase == "if_cond":
            self._step_if_cond(state, frame)
        elif frame.phase == "if_branch":
            self._step_if_branch(state, frame)
        elif frame.phase == "begin_next":
            self._step_begin_next(state, frame)
        elif frame.phase == "while_cond":
            self._step_while_cond(state, frame)
        elif frame.phase == "while_body":
            self._step_while_body(state, frame)
        elif frame.phase == "for_body":
            self._step_for_body(state, frame)
        elif frame.phase == "set_value":
            self._step_set_value(state, frame)
        elif frame.phase == "let_bindings":
            self._step_let_bindings(state, frame)
        elif frame.phase == "let_body":
            self._step_let_body(state, frame)
        elif frame.phase == "lambda_body":
            self._step_lambda_body(state, frame)
        elif frame.phase == "eval_inner":
            self._step_eval_inner(state, frame)
        elif frame.phase == "return_value":
            self._step_return_value(state, frame)
        elif frame.phase == "defun_body":
            self._step_defun_body(state, frame)
        elif frame.phase == "defclass_methods":
            self._step_defclass_methods(state, frame)
        elif frame.phase == "defmacro":
            self._step_defmacro(state, frame)
        elif frame.phase == "super_args":
            self._step_super_args(state, frame)
        else:
            raise ValueError(f"Unknown phase: {frame.phase}")

        return state.done

    def run(
        self,
        state: EvaluatorState,
        max_steps: int = None,
        timeout: float = None,
        on_complete=None,
    ) -> Any:
        """
        Run evaluation until complete or limits reached.

        This method is thread-safe - only one evaluation can run at a time
        per evaluator instance. Concurrent calls will block until the previous
        evaluation completes.

        Args:
            state: The evaluation state to run
            max_steps: Maximum number of steps (None = unlimited)
            timeout: Maximum time in seconds (None = unlimited)
            on_complete: Optional callback function that takes a single argument (the result).
                         Called when evaluation completes successfully.

        Returns:
            The final result if evaluation completed, None otherwise

        Raises:
            EvaluationInterrupted: If interrupted
            EvaluationTimeout: If timeout exceeded
        """
        with self._eval_lock:
            import time

            start_time = time.time() if timeout else None

            # Track current state for external stats access
            self._current_state = state

            # Start statistics tracking if not already started
            if state.stats.get_start_time() is None:
                state.stats._start()

            try:
                while not state.done:
                    self.step(state)

                    if max_steps and state.stats.get_step_count() >= max_steps:
                        break

                    if timeout and (time.time() - start_time) > timeout:
                        raise EvaluationTimeout(
                            f"Evaluation exceeded timeout of {timeout} seconds"
                        )

                result = state.result if state.done else None

                # Mark evaluation as complete if done
                if state.done:
                    state.stats._complete()
                    # Call the completion callback if provided
                    if on_complete is not None:
                        on_complete(result)

                return result
            except Exception:
                # Mark as complete even on exception so end_time is available
                state.stats._complete()
                raise

    def evaluate(
        self, expr, env: dict = None, timeout: float = None, on_complete=None
    ) -> Any:
        """
        Convenience method matching the recursive evaluator API.

        Args:
            expr: Expression to evaluate (parsed)
            env: Environment dict
            timeout: Optional timeout in seconds
            on_complete: Optional callback function that takes a single argument (the result).
                         Called when evaluation completes successfully.

        Returns:
            The evaluation result
        """
        state = self.create_state(expr, env)
        return self.run(state, timeout=timeout, on_complete=on_complete)

    def evaluate_script(
        self, script: str, env: dict = None, timeout: float = None, on_complete=None
    ) -> Any:
        """Convenience method to parse and evaluate a script."""
        expr = self.parse(script)
        return self.evaluate(expr, env, timeout, on_complete=on_complete)

    # === Step implementations ===

    def _pop_frame(self, state: EvaluatorState, result: Any):
        """Pop the current frame and propagate result."""
        state.stack.pop()
        if state.stack:
            state.stack[-1].results.append(result)
        else:
            state.result = result
            state.done = True

    def _push_frame(self, state: EvaluatorState, expr: Any, env: dict):
        """Push a new evaluation frame."""
        state.stack.append(EvalFrame(expr=expr, env=env))

    def _step_init(self, state: EvaluatorState, frame: EvalFrame):
        """Handle initial evaluation of an expression."""
        expr = frame.expr
        env = frame.env

        # Handle atoms
        if isinstance(expr, Symbol):
            if expr.value == "nil":
                self._pop_frame(state, None)
            elif expr.value == "t":
                self._pop_frame(state, True)
            else:
                result = self._lookup_symbol(expr.value, env, state)
                self._pop_frame(state, result)
            return

        if not isinstance(expr, list):
            self._pop_frame(state, expr)
            return

        if not expr:
            self._pop_frame(state, [])
            return

        head = expr[0]
        if not isinstance(head, Symbol):
            raise ValueError(f"Invalid expression head: {head}")

        name = head.value
        args = expr[1:]

        # Handle special forms
        if name == "if":
            frame.phase = "if_cond"
            frame.extra["args"] = args
            self._push_frame(state, args[0], env)

        elif name == "begin":
            if not args:
                self._pop_frame(state, None)
            else:
                frame.phase = "begin_next"
                frame.extra["args"] = args
                frame.index = 0
                self._push_frame(state, args[0], env)

        elif name == "while":
            frame.phase = "while_cond"
            frame.extra["condition"] = args[0]
            frame.extra["body"] = args[1]
            self._push_frame(state, args[0], env)

        elif name == "for":
            # Evaluate the collection first
            frame.phase = "for_body"
            frame.extra["var_name"] = args[0].value
            frame.extra["body"] = args[2]
            frame.extra["iterator"] = None
            frame.index = 0
            # First, evaluate the collection
            self._push_frame(state, args[1], env)

        elif name == "set":
            frame.phase = "set_value"
            frame.extra["var_name"] = args[0].value
            self._push_frame(state, args[1], env)

        elif name == "quote":
            self._pop_frame(state, args[0])

        elif name == "lambda":
            # Create a serializable closure
            params = args[0]
            if isinstance(params, Symbol) and params.value == "nil":
                params = []
            body = list(args[1:])
            # Capture environment snapshot
            env_snapshot = self._capture_env(env)
            closure = Closure(params=params, body=body, env_snapshot=env_snapshot)
            self._pop_frame(state, closure)

        elif name == "return":
            frame.phase = "return_value"
            self._push_frame(state, args[0], env)

        elif name == "let":
            bindings = args[0]
            body = args[1:]
            local_env = {"__outer__": env}
            frame.phase = "let_bindings"
            frame.extra["bindings"] = bindings
            frame.extra["body"] = body
            frame.extra["local_env"] = local_env
            frame.index = 0
            if bindings:
                # Evaluate first binding value
                self._push_frame(state, bindings[0][1], local_env)
            else:
                # No bindings, go to body
                frame.phase = "let_body"
                frame.index = 0
                if body:
                    self._push_frame(state, body[0], local_env)
                else:
                    self._pop_frame(state, None)

        elif name == "defun":
            func_name = args[0].value
            params = args[1]
            if isinstance(params, Symbol) and params.value == "nil":
                params = []
            body = list(args[2:])
            env_snapshot = self._capture_env(env)
            closure = Closure(params=params, body=body, env_snapshot=env_snapshot)
            env[func_name] = closure
            self._pop_frame(state, closure)

        elif name == "defmacro":
            macro_name = args[0].value
            params = args[1]
            if isinstance(params, Symbol) and params.value == "nil":
                params = []
            body = args[2] if len(args) == 3 else [Symbol("begin")] + list(args[2:])
            state.user_macros[macro_name] = {"params": params, "body": body}
            self._pop_frame(state, Symbol(macro_name))

        elif name == "eval":
            frame.phase = "eval_inner"
            self._push_frame(state, args[0], env)

        elif name == "root":
            self._pop_frame(state, state.root_expr)

        elif name == "super":
            # (super self method args...)
            frame.phase = "super_args"
            frame.extra["method_name"] = (
                args[1].value if isinstance(args[1], Symbol) else args[1]
            )
            frame.extra["remaining_args"] = args[2:]
            frame.index = 0
            # Evaluate self first
            self._push_frame(state, args[0], env)

        elif name == "defclass":
            self._handle_defclass(state, frame, args)

        # Check for user macros
        elif name in state.user_macros:
            macro_def = state.user_macros[name]
            params = macro_def["params"]
            body = macro_def["body"]
            # Build substitution map
            subst_map = {}
            for i, param in enumerate(params):
                param_name = param.value if isinstance(param, Symbol) else param
                if i < len(args):
                    subst_map[param_name] = args[i]
                else:
                    subst_map[param_name] = Symbol("nil")
            # Return substituted code (not evaluated)
            substituted = self._substitute(body, subst_map)
            self._pop_frame(state, substituted)

        # Check for built-in callbacks or user functions
        elif name in self.built_in_callbacks or name in self.cfos_callbacks:
            frame.phase = "eval_args"
            frame.extra["func_name"] = name
            frame.extra["args"] = args
            frame.index = 0
            if args:
                self._push_frame(state, args[0], env)
            else:
                frame.phase = "apply"

        else:
            # Try to find in environment
            try:
                func = self._lookup_symbol(name, env, state)
                frame.phase = "eval_args"
                frame.extra["func"] = func
                frame.extra["args"] = args
                frame.index = 0
                if args:
                    self._push_frame(state, args[0], env)
                else:
                    frame.phase = "apply"
            except NameError:
                raise ValueError(f"Unknown function or special form: {name}")

    def _step_eval_args(self, state: EvaluatorState, frame: EvalFrame):
        """Continue evaluating function arguments."""
        args = frame.extra["args"]
        frame.index += 1

        if frame.index < len(args):
            # More args to evaluate
            self._push_frame(state, args[frame.index], frame.env)
        else:
            # All args evaluated, apply function
            frame.phase = "apply"

    def _step_apply(self, state: EvaluatorState, frame: EvalFrame):
        """Apply a function to evaluated arguments."""
        evaled_args = frame.results

        if "func_name" in frame.extra:
            func_name = frame.extra["func_name"]
            func = self.built_in_callbacks.get(func_name) or self.cfos_callbacks.get(
                func_name
            )
            result = func(*evaled_args)
            self._pop_frame(state, result)
        elif "func" in frame.extra:
            func = frame.extra["func"]
            if isinstance(func, Closure):
                # Execute the closure body
                self._call_closure(state, frame, func, evaled_args)
            elif callable(func):
                result = func(*evaled_args)
                self._pop_frame(state, result)
            else:
                raise TypeError(f"Not callable: {func}")
        else:
            raise ValueError("No function to apply")

    def _call_closure(
        self, state: EvaluatorState, frame: EvalFrame, closure: Closure, args: list
    ):
        """Set up evaluation of a closure body."""
        local_env = {"__outer__": closure.env_snapshot}
        params = closure.params

        # Handle parameters
        if isinstance(params, list) and len(params) > 0:
            if isinstance(params[0], Symbol) and params[0].value == "&rest":
                local_env[params[1].value] = list(args)
            else:
                if len(args) != len(params):
                    raise TypeError(
                        f"Arg mismatch: expected {len(params)}, got {len(args)}"
                    )
                for param, arg in zip(params, args):
                    param_name = param.value if isinstance(param, Symbol) else param
                    local_env[param_name] = arg
        elif args:
            raise TypeError("Arg mismatch: function takes no arguments")

        # Replace current frame with body evaluation
        body = closure.body
        state.stack.pop()

        if len(body) == 1:
            self._push_frame(state, body[0], local_env)
        else:
            # Multiple body expressions - wrap in begin
            begin_expr = [Symbol("begin")] + body
            self._push_frame(state, begin_expr, local_env)

    def _step_if_cond(self, state: EvaluatorState, frame: EvalFrame):
        """Handle if after condition is evaluated."""
        cond_result = frame.results[-1]
        args = frame.extra["args"]

        frame.phase = "if_branch"
        if cond_result:
            self._push_frame(state, args[1], frame.env)
        elif len(args) > 2:
            self._push_frame(state, args[2], frame.env)
        else:
            self._pop_frame(state, None)

    def _step_if_branch(self, state: EvaluatorState, frame: EvalFrame):
        """Handle if after branch is evaluated."""
        result = frame.results[-1]
        self._pop_frame(state, result)

    def _step_begin_next(self, state: EvaluatorState, frame: EvalFrame):
        """Continue evaluating begin expressions."""
        args = frame.extra["args"]
        frame.index += 1

        if frame.index < len(args):
            self._push_frame(state, args[frame.index], frame.env)
        else:
            # Last result is the result
            result = frame.results[-1] if frame.results else None
            self._pop_frame(state, result)

    def _step_while_cond(self, state: EvaluatorState, frame: EvalFrame):
        """Handle while after condition is evaluated."""
        cond_result = frame.results[-1]

        if cond_result:
            frame.phase = "while_body"
            frame.results = []  # Clear for body evaluation
            self._push_frame(state, frame.extra["body"], frame.env)
        else:
            self._pop_frame(state, None)

    def _step_while_body(self, state: EvaluatorState, frame: EvalFrame):
        """Handle while after body is evaluated."""
        # Go back to condition
        frame.phase = "while_cond"
        frame.results = []
        self._push_frame(state, frame.extra["condition"], frame.env)

    def _step_for_body(self, state: EvaluatorState, frame: EvalFrame):
        """Handle for loop iteration."""
        if frame.extra["iterator"] is None:
            # First call - results[0] is the evaluated collection
            collection = frame.results[-1]
            frame.extra["iterator"] = list(collection)
            frame.extra["iter_index"] = 0
            frame.results = []
        else:
            # Body completed, move to next
            frame.extra["iter_index"] += 1
            frame.results = []

        iterator = frame.extra["iterator"]
        iter_index = frame.extra["iter_index"]

        if iter_index < len(iterator):
            # Set loop variable and evaluate body
            frame.env[frame.extra["var_name"]] = iterator[iter_index]
            self._push_frame(state, frame.extra["body"], frame.env)
        else:
            self._pop_frame(state, None)

    def _step_set_value(self, state: EvaluatorState, frame: EvalFrame):
        """Handle set after value is evaluated."""
        value = frame.results[-1]
        frame.env[frame.extra["var_name"]] = value
        self._pop_frame(state, value)

    def _step_let_bindings(self, state: EvaluatorState, frame: EvalFrame):
        """Handle let bindings evaluation."""
        bindings = frame.extra["bindings"]
        local_env = frame.extra["local_env"]

        # Store the binding result
        binding_name = bindings[frame.index][0].value
        local_env[binding_name] = frame.results[-1]
        frame.index += 1

        if frame.index < len(bindings):
            # More bindings
            self._push_frame(state, bindings[frame.index][1], local_env)
        else:
            # All bindings done, evaluate body
            frame.phase = "let_body"
            body = frame.extra["body"]
            frame.index = 0
            frame.results = []
            if body:
                self._push_frame(state, body[0], local_env)
            else:
                self._pop_frame(state, None)

    def _step_let_body(self, state: EvaluatorState, frame: EvalFrame):
        """Handle let body evaluation."""
        body = frame.extra["body"]
        local_env = frame.extra["local_env"]
        frame.index += 1

        if frame.index < len(body):
            self._push_frame(state, body[frame.index], local_env)
        else:
            result = frame.results[-1] if frame.results else None
            self._pop_frame(state, result)

    def _step_lambda_body(self, state: EvaluatorState, frame: EvalFrame):
        """Handle lambda body evaluation (during closure call)."""
        body = frame.extra["body"]
        local_env = frame.extra["local_env"]
        frame.index += 1

        if frame.index < len(body):
            self._push_frame(state, body[frame.index], local_env)
        else:
            result = frame.results[-1] if frame.results else None
            self._pop_frame(state, result)

    def _step_eval_inner(self, state: EvaluatorState, frame: EvalFrame):
        """Handle eval - the inner expression has been evaluated, now evaluate it."""
        code = frame.results[-1]
        state.stack.pop()
        self._push_frame(state, code, frame.env)

    def _step_return_value(self, state: EvaluatorState, frame: EvalFrame):
        """Handle return - propagate value up, unwinding the stack."""
        value = frame.results[-1]
        # Pop frames until we find a function boundary or empty
        # For simplicity, return pops to the next function call or root
        state.stack.pop()

        # Unwind until we hit an apply frame or empty stack
        while state.stack:
            top = state.stack[-1]
            if top.phase in ("apply", "lambda_body"):
                state.stack.pop()
                break
            state.stack.pop()

        if state.stack:
            state.stack[-1].results.append(value)
        else:
            state.result = value
            state.done = True

    def _step_defun_body(self, state: EvaluatorState, frame: EvalFrame):
        """Handle defun body lambda creation."""
        closure = frame.results[-1]
        func_name = frame.extra["func_name"]
        frame.env[func_name] = closure
        self._pop_frame(state, closure)

    def _step_defmacro(self, state: EvaluatorState, frame: EvalFrame):
        """Handle defmacro definition."""
        # Already handled in init
        pass

    def _step_super_args(self, state: EvaluatorState, frame: EvalFrame):
        """Handle super call argument evaluation."""
        remaining = frame.extra["remaining_args"]

        if frame.index < len(remaining):
            frame.index += 1
            self._push_frame(state, remaining[frame.index - 1], frame.env)
        else:
            # All args evaluated: results[0] is self, rest are args
            self_obj = frame.results[0]
            method_args = frame.results[1:]
            method_name = frame.extra["method_name"]
            result = self.built_in_callbacks["send"](
                self_obj, method_name, *method_args, super=True
            )
            self._pop_frame(state, result)

    def _handle_defclass(self, state: EvaluatorState, frame: EvalFrame, args: list):
        """Handle defclass special form."""
        name = args[0].value
        rest = args[1:]
        env = frame.env

        super_cls_dict = None
        methods_start = 0

        if rest and isinstance(rest[0], Symbol):
            super_constructor = self._lookup_symbol(rest[0].value, env, state)
            super_cls_dict = getattr(super_constructor, "_cls_dict", None)
            methods_start = 1
        elif (
            rest
            and isinstance(rest[0], list)
            and rest[0]
            and isinstance(rest[0][0], Symbol)
        ):
            first = rest[0]
            if len(first) == 1 and isinstance(first[0], Symbol):
                super_constructor = self._lookup_symbol(first[0].value, env, state)
                super_cls_dict = getattr(super_constructor, "_cls_dict", None)
                methods_start = 1

        methods = rest[methods_start:]

        cls = self.built_in_callbacks["dict"]()
        if super_cls_dict is not None:
            self.built_in_callbacks["set-attr"](cls, "__super__", super_cls_dict)

        evaluator = self  # Capture for closures

        # Default init
        if "init" not in [m[0].value for m in methods if isinstance(m, list) and m]:

            def default_init(self_inst, *init_args, super_cls_dict=super_cls_dict):
                if super_cls_dict:
                    super_init = evaluator.built_in_callbacks["get-attr"](
                        super_cls_dict, "init"
                    )
                    super_init(self_inst, *init_args)
                return self_inst

            self.built_in_callbacks["set-attr"](cls, "init", default_init)

        # Default finalize
        if "finalize" not in [m[0].value for m in methods if isinstance(m, list) and m]:

            def default_finalize(self_inst, super_cls_dict=super_cls_dict):
                if super_cls_dict:
                    super_fin = evaluator.built_in_callbacks["get-attr"](
                        super_cls_dict, "finalize"
                    )
                    super_fin(self_inst)
                return None

            self.built_in_callbacks["set-attr"](cls, "finalize", default_finalize)

        # Process methods - create closures
        for method in methods:
            if isinstance(method, list) and method:
                method_name = method[0].value
                method_params = method[1]
                if isinstance(method_params, Symbol) and method_params.value == "nil":
                    method_params = []
                method_body = list(method[2:])
                env_snapshot = self._capture_env(env)
                closure = Closure(
                    params=method_params, body=method_body, env_snapshot=env_snapshot
                )

                # Create a callable wrapper that invokes the closure properly
                def make_method_wrapper(closure=closure):
                    def method_wrapper(self_inst, *args):
                        # We need to evaluate the closure - for now use a simple approach
                        # This is a sync wrapper that creates a temporary state and runs it
                        temp_state = EvaluatorState(
                            stack=[],
                            root_expr=state.root_expr,
                            global_env=state.global_env,
                            user_macros=state.user_macros,
                        )
                        local_env = {"__outer__": closure.env_snapshot}
                        params = closure.params
                        all_args = (self_inst,) + args

                        if isinstance(params, list) and len(params) > 0:
                            if (
                                isinstance(params[0], Symbol)
                                and params[0].value == "&rest"
                            ):
                                local_env[params[1].value] = list(all_args)
                            else:
                                for param, arg in zip(params, all_args):
                                    param_name = (
                                        param.value
                                        if isinstance(param, Symbol)
                                        else param
                                    )
                                    local_env[param_name] = arg

                        body = closure.body
                        if len(body) == 1:
                            temp_state.stack.append(
                                EvalFrame(expr=body[0], env=local_env)
                            )
                        else:
                            temp_state.stack.append(
                                EvalFrame(expr=[Symbol("begin")] + body, env=local_env)
                            )

                        return evaluator.run(temp_state)

                    return method_wrapper

                self.built_in_callbacks["set-attr"](
                    cls, method_name, make_method_wrapper()
                )

        # Create constructor
        def constructor(*init_args, cls_ref=cls):
            self_inst = evaluator.built_in_callbacks["dict"]()
            evaluator.built_in_callbacks["set-attr"](self_inst, "__class__", cls_ref)
            init_func = evaluator.built_in_callbacks["get-attr"](cls_ref, "init")
            init_func(self_inst, *init_args)
            return self_inst

        constructor._cls_dict = cls
        env[name] = constructor
        self._pop_frame(state, constructor)

    def _step_defclass_methods(self, state: EvaluatorState, frame: EvalFrame):
        """Continue defining class methods."""
        # This is handled inline in _handle_defclass for simplicity
        pass

    # _lookup_symbol() and _substitute() are inherited from SymbolLookupMixin

    def _capture_env(self, env: dict) -> dict:
        """Create a deep copy of the environment chain for closure capture."""
        if env is None:
            return {}

        result = {}
        for key, value in env.items():
            if key == "__outer__":
                result["__outer__"] = self._capture_env(value)
            else:
                # Deep copy values where possible
                if isinstance(value, (int, float, str, bool, type(None))):
                    result[key] = value
                elif isinstance(value, list):
                    result[key] = copy.deepcopy(value)
                elif isinstance(value, dict):
                    result[key] = copy.deepcopy(value)
                elif isinstance(value, Closure):
                    result[key] = value  # Closures are already serializable
                else:
                    # Keep reference for non-serializable (Python objects)
                    result[key] = value
        return result


class AsyncStacklessCFOSScriptEvaluator(ParserMixin, SymbolLookupMixin):
    """
    Async stackless evaluator with serializable state.

    Combines the stackless evaluation approach with async/await for I/O operations.
    State can be paused, serialized, and resumed on a different machine.

    Usage:
        evaluator = AsyncStacklessCFOSScriptEvaluator()
        state = evaluator.create_state('(+ 1 2 3)')

        # Run until done
        result = await evaluator.run(state)

        # Or step-by-step for fine-grained control
        while not state.done:
            await evaluator.step(state)

        # Serialize and resume later
        json_state = state.to_json()
        restored_state = EvaluatorState.from_json(json_state)
        result = await evaluator.run(restored_state)
    """

    def __init__(
        self,
        built_in_sources=None,
        cfos_callback_sources=None,
        cfos_macro_sources=None,
        async_callbacks=None,
    ):
        """
        Initialize the async stackless evaluator.

        Args:
            built_in_sources: Dict of built-in function source code
            cfos_callback_sources: Dict of S-expression callback sources
            cfos_macro_sources: Dict of S-expression macro sources
            async_callbacks: Dict of async callback functions for I/O
        """
        self.built_in_callbacks = load_restricted_functions(
            built_in_sources or BUILT_IN_SOURCES
        )
        self.async_callbacks = async_callbacks or {}
        self.cfos_callbacks = {}
        self.cfos_macros = {}
        self._interrupted = False
        self._paused = False
        self._pause_event = asyncio.Event()
        self._pause_event.set()
        self._eval_lock = asyncio.Lock()  # For serializing evaluate() calls
        self._current_state = None  # Track current state for stats access

    # === Statistics API ===

    def get_stats(self) -> EvaluationStats:
        """
        Get the evaluation statistics from the current or most recent state.

        For stackless evaluators, stats are stored in the EvaluatorState.
        This method provides convenient access to the stats of the currently
        running or most recently run state.

        Returns:
            EvaluationStats object, or None if no state has been run yet.
        """
        if self._current_state is not None:
            return self._current_state.get_stats()
        return None

    def pause(self):
        """Pause evaluation."""
        self._paused = True
        self._pause_event.clear()

    def resume(self):
        """Resume paused evaluation."""
        self._paused = False
        self._pause_event.set()

    def is_paused(self) -> bool:
        """Check if paused."""
        return self._paused

    def interrupt(self):
        """Interrupt evaluation."""
        self._interrupted = True

    def reset_interrupt(self):
        """Reset interrupt flag."""
        self._interrupted = False

    async def _check_interrupted(self):
        """Check for interrupt or pause."""
        if self._interrupted:
            raise EvaluationInterrupted("Evaluation was interrupted")
        await self._pause_event.wait()
        await asyncio.sleep(0)  # Yield control

    # parse() method is inherited from ParserMixin

    def create_state(self, script_or_expr, env: dict = None) -> EvaluatorState:
        """Create a new evaluation state."""
        if isinstance(script_or_expr, str):
            expr = self.parse(script_or_expr)
        else:
            expr = script_or_expr

        global_env = env.copy() if env else {}

        return EvaluatorState(
            stack=[EvalFrame(expr=expr, env=global_env)],
            root_expr=expr,
            global_env=global_env,
        )

    async def step(self, state: EvaluatorState) -> bool:
        """Execute a single evaluation step (async)."""
        await self._check_interrupted()

        if state.done or not state.stack:
            state.done = True
            return True

        # Increment step counter
        state.stats.increment_step()

        frame = state.stack[-1]

        # Dispatch based on expression type and phase
        if frame.phase == "init":
            await self._step_init(state, frame)
        elif frame.phase == "eval_args":
            await self._step_eval_args(state, frame)
        elif frame.phase == "apply":
            await self._step_apply(state, frame)
        elif frame.phase == "if_cond":
            await self._step_if_cond(state, frame)
        elif frame.phase == "if_branch":
            await self._step_if_branch(state, frame)
        elif frame.phase == "begin_next":
            await self._step_begin_next(state, frame)
        elif frame.phase == "while_cond":
            await self._step_while_cond(state, frame)
        elif frame.phase == "while_body":
            await self._step_while_body(state, frame)
        elif frame.phase == "for_body":
            await self._step_for_body(state, frame)
        elif frame.phase == "set_value":
            await self._step_set_value(state, frame)
        elif frame.phase == "let_bindings":
            await self._step_let_bindings(state, frame)
        elif frame.phase == "let_body":
            await self._step_let_body(state, frame)
        elif frame.phase == "eval_inner":
            await self._step_eval_inner(state, frame)
        elif frame.phase == "return_value":
            await self._step_return_value(state, frame)
        elif frame.phase == "super_args":
            await self._step_super_args(state, frame)
        elif frame.phase == "await_result":
            await self._step_await_result(state, frame)
        else:
            raise ValueError(f"Unknown phase: {frame.phase}")

        return state.done

    async def run(
        self,
        state: EvaluatorState,
        max_steps: int = None,
        timeout: float = None,
        on_complete=None,
    ) -> Any:
        """
        Run evaluation until complete or limits reached.

        This method is coroutine-safe - only one evaluation can run at a time
        per evaluator instance. Concurrent calls will await until the previous
        evaluation completes.

        Args:
            state: The evaluation state to run
            max_steps: Maximum number of steps (None = unlimited)
            timeout: Maximum time in seconds (None = unlimited)
            on_complete: Optional callback function that takes a single argument (the result).
                         Can be a sync function or async coroutine.
                         Called when evaluation completes successfully.
        """
        async with self._eval_lock:
            import time

            start_time = time.time() if timeout else None

            # Track current state for external stats access
            self._current_state = state

            # Start statistics tracking if not already started
            if state.stats.get_start_time() is None:
                state.stats._start()

            try:
                while not state.done:
                    await self.step(state)

                    if max_steps and state.stats.get_step_count() >= max_steps:
                        break

                    if timeout and (time.time() - start_time) > timeout:
                        raise EvaluationTimeout(
                            f"Evaluation exceeded timeout of {timeout} seconds"
                        )

                result = state.result if state.done else None

                # Mark evaluation as complete if done
                if state.done:
                    state.stats._complete()
                    # Call the completion callback if provided
                    if on_complete is not None:
                        callback_result = on_complete(result)
                        if hasattr(callback_result, "__await__"):
                            await callback_result

                return result
            except Exception:
                # Mark as complete even on exception so end_time is available
                state.stats._complete()
                raise

    async def evaluate(
        self, expr, env: dict = None, timeout: float = None, on_complete=None
    ) -> Any:
        """Evaluate an expression.

        Args:
            expr: Expression to evaluate (parsed)
            env: Environment dict
            timeout: Optional timeout in seconds
            on_complete: Optional callback function that takes a single argument (the result).
                         Can be a sync function or async coroutine.
                         Called when evaluation completes successfully.
        """
        state = self.create_state(expr, env)
        return await self.run(state, timeout=timeout, on_complete=on_complete)

    async def evaluate_script(
        self, script: str, env: dict = None, timeout: float = None, on_complete=None
    ) -> Any:
        """Parse and evaluate a script."""
        expr = self.parse(script)
        return await self.evaluate(expr, env, timeout, on_complete=on_complete)

    # === Helper methods ===

    def _pop_frame(self, state: EvaluatorState, result: Any):
        """Pop frame and propagate result."""
        state.stack.pop()
        if state.stack:
            state.stack[-1].results.append(result)
        else:
            state.result = result
            state.done = True

    def _push_frame(self, state: EvaluatorState, expr: Any, env: dict):
        """Push new frame."""
        state.stack.append(EvalFrame(expr=expr, env=env))

    async def _step_init(self, state: EvaluatorState, frame: EvalFrame):
        """Handle initial evaluation."""
        expr = frame.expr
        env = frame.env

        if isinstance(expr, Symbol):
            if expr.value == "nil":
                self._pop_frame(state, None)
            elif expr.value == "t":
                self._pop_frame(state, True)
            else:
                result = self._lookup_symbol(expr.value, env, state)
                self._pop_frame(state, result)
            return

        if not isinstance(expr, list):
            self._pop_frame(state, expr)
            return

        if not expr:
            self._pop_frame(state, [])
            return

        head = expr[0]
        if not isinstance(head, Symbol):
            raise ValueError(f"Invalid expression head: {head}")

        name = head.value
        args = expr[1:]

        # Special forms
        if name == "if":
            frame.phase = "if_cond"
            frame.extra["args"] = args
            self._push_frame(state, args[0], env)

        elif name == "begin":
            if not args:
                self._pop_frame(state, None)
            else:
                frame.phase = "begin_next"
                frame.extra["args"] = args
                frame.index = 0
                self._push_frame(state, args[0], env)

        elif name == "while":
            frame.phase = "while_cond"
            frame.extra["condition"] = args[0]
            frame.extra["body"] = args[1]
            self._push_frame(state, args[0], env)

        elif name == "for":
            frame.phase = "for_body"
            frame.extra["var_name"] = args[0].value
            frame.extra["body"] = args[2]
            frame.extra["iterator"] = None
            frame.index = 0
            self._push_frame(state, args[1], env)

        elif name == "set":
            frame.phase = "set_value"
            frame.extra["var_name"] = args[0].value
            self._push_frame(state, args[1], env)

        elif name == "quote":
            self._pop_frame(state, args[0])

        elif name == "lambda":
            params = args[0]
            if isinstance(params, Symbol) and params.value == "nil":
                params = []
            body = list(args[1:])
            env_snapshot = self._capture_env(env)
            closure = Closure(params=params, body=body, env_snapshot=env_snapshot)
            self._pop_frame(state, closure)

        elif name == "return":
            frame.phase = "return_value"
            self._push_frame(state, args[0], env)

        elif name == "let":
            bindings = args[0]
            body = args[1:]
            local_env = {"__outer__": env}
            frame.phase = "let_bindings"
            frame.extra["bindings"] = bindings
            frame.extra["body"] = body
            frame.extra["local_env"] = local_env
            frame.index = 0
            if bindings:
                self._push_frame(state, bindings[0][1], local_env)
            else:
                frame.phase = "let_body"
                frame.index = 0
                if body:
                    self._push_frame(state, body[0], local_env)
                else:
                    self._pop_frame(state, None)

        elif name == "defun":
            func_name = args[0].value
            params = args[1]
            if isinstance(params, Symbol) and params.value == "nil":
                params = []
            body = list(args[2:])
            env_snapshot = self._capture_env(env)
            closure = Closure(params=params, body=body, env_snapshot=env_snapshot)
            env[func_name] = closure
            self._pop_frame(state, closure)

        elif name == "defmacro":
            macro_name = args[0].value
            params = args[1]
            if isinstance(params, Symbol) and params.value == "nil":
                params = []
            body = args[2] if len(args) == 3 else [Symbol("begin")] + list(args[2:])
            state.user_macros[macro_name] = {"params": params, "body": body}
            self._pop_frame(state, Symbol(macro_name))

        elif name == "eval":
            frame.phase = "eval_inner"
            self._push_frame(state, args[0], env)

        elif name == "root":
            self._pop_frame(state, state.root_expr)

        elif name == "await":
            frame.phase = "await_result"
            self._push_frame(state, args[0], env)

        elif name == "super":
            frame.phase = "super_args"
            frame.extra["method_name"] = (
                args[1].value if isinstance(args[1], Symbol) else args[1]
            )
            frame.extra["remaining_args"] = args[2:]
            frame.index = 0
            self._push_frame(state, args[0], env)

        elif name == "defclass":
            await self._handle_defclass(state, frame, args)

        elif name in state.user_macros:
            macro_def = state.user_macros[name]
            params = macro_def["params"]
            body = macro_def["body"]
            subst_map = {}
            for i, param in enumerate(params):
                param_name = param.value if isinstance(param, Symbol) else param
                if i < len(args):
                    subst_map[param_name] = args[i]
                else:
                    subst_map[param_name] = Symbol("nil")
            substituted = self._substitute(body, subst_map)
            self._pop_frame(state, substituted)

        elif name in self.async_callbacks:
            frame.phase = "eval_args"
            frame.extra["func_name"] = name
            frame.extra["is_async"] = True
            frame.extra["args"] = args
            frame.index = 0
            if args:
                self._push_frame(state, args[0], env)
            else:
                frame.phase = "apply"

        elif name in self.built_in_callbacks or name in self.cfos_callbacks:
            frame.phase = "eval_args"
            frame.extra["func_name"] = name
            frame.extra["is_async"] = False
            frame.extra["args"] = args
            frame.index = 0
            if args:
                self._push_frame(state, args[0], env)
            else:
                frame.phase = "apply"

        else:
            try:
                func = self._lookup_symbol(name, env, state)
                frame.phase = "eval_args"
                frame.extra["func"] = func
                frame.extra["args"] = args
                frame.index = 0
                if args:
                    self._push_frame(state, args[0], env)
                else:
                    frame.phase = "apply"
            except NameError:
                raise ValueError(f"Unknown function or special form: {name}")

    async def _step_eval_args(self, state: EvaluatorState, frame: EvalFrame):
        """Continue evaluating arguments."""
        args = frame.extra["args"]
        frame.index += 1

        if frame.index < len(args):
            self._push_frame(state, args[frame.index], frame.env)
        else:
            frame.phase = "apply"

    async def _step_apply(self, state: EvaluatorState, frame: EvalFrame):
        """Apply function to arguments."""
        evaled_args = frame.results

        if "func_name" in frame.extra:
            func_name = frame.extra["func_name"]
            is_async = frame.extra.get("is_async", False)

            if is_async:
                func = self.async_callbacks[func_name]
                result = await func(*evaled_args)
            else:
                func = self.built_in_callbacks.get(
                    func_name
                ) or self.cfos_callbacks.get(func_name)
                result = func(*evaled_args)

            self._pop_frame(state, result)
        elif "func" in frame.extra:
            func = frame.extra["func"]
            if isinstance(func, Closure):
                await self._call_closure(state, frame, func, evaled_args)
            elif callable(func):
                result = func(*evaled_args)
                if hasattr(result, "__await__"):
                    result = await result
                self._pop_frame(state, result)
            else:
                raise TypeError(f"Not callable: {func}")
        else:
            raise ValueError("No function to apply")

    async def _call_closure(
        self, state: EvaluatorState, frame: EvalFrame, closure: Closure, args: list
    ):
        """Set up closure body evaluation."""
        local_env = {"__outer__": closure.env_snapshot}
        params = closure.params

        if isinstance(params, list) and len(params) > 0:
            if isinstance(params[0], Symbol) and params[0].value == "&rest":
                local_env[params[1].value] = list(args)
            else:
                if len(args) != len(params):
                    raise TypeError(
                        f"Arg mismatch: expected {len(params)}, got {len(args)}"
                    )
                for param, arg in zip(params, args):
                    param_name = param.value if isinstance(param, Symbol) else param
                    local_env[param_name] = arg
        elif args:
            raise TypeError("Arg mismatch: function takes no arguments")

        body = closure.body
        state.stack.pop()

        if len(body) == 1:
            self._push_frame(state, body[0], local_env)
        else:
            self._push_frame(state, [Symbol("begin")] + body, local_env)

    async def _step_if_cond(self, state: EvaluatorState, frame: EvalFrame):
        """Handle if after condition evaluated."""
        cond_result = frame.results[-1]
        args = frame.extra["args"]

        frame.phase = "if_branch"
        if cond_result:
            self._push_frame(state, args[1], frame.env)
        elif len(args) > 2:
            self._push_frame(state, args[2], frame.env)
        else:
            self._pop_frame(state, None)

    async def _step_if_branch(self, state: EvaluatorState, frame: EvalFrame):
        """Handle if after branch evaluated."""
        result = frame.results[-1]
        self._pop_frame(state, result)

    async def _step_begin_next(self, state: EvaluatorState, frame: EvalFrame):
        """Continue begin expressions."""
        args = frame.extra["args"]
        frame.index += 1

        if frame.index < len(args):
            self._push_frame(state, args[frame.index], frame.env)
        else:
            result = frame.results[-1] if frame.results else None
            self._pop_frame(state, result)

    async def _step_while_cond(self, state: EvaluatorState, frame: EvalFrame):
        """Handle while after condition evaluated."""
        cond_result = frame.results[-1]

        if cond_result:
            frame.phase = "while_body"
            frame.results = []
            self._push_frame(state, frame.extra["body"], frame.env)
        else:
            self._pop_frame(state, None)

    async def _step_while_body(self, state: EvaluatorState, frame: EvalFrame):
        """Handle while after body evaluated."""
        frame.phase = "while_cond"
        frame.results = []
        self._push_frame(state, frame.extra["condition"], frame.env)

    async def _step_for_body(self, state: EvaluatorState, frame: EvalFrame):
        """Handle for loop iteration."""
        if frame.extra["iterator"] is None:
            collection = frame.results[-1]
            frame.extra["iterator"] = list(collection)
            frame.extra["iter_index"] = 0
            frame.results = []
        else:
            frame.extra["iter_index"] += 1
            frame.results = []

        iterator = frame.extra["iterator"]
        iter_index = frame.extra["iter_index"]

        if iter_index < len(iterator):
            frame.env[frame.extra["var_name"]] = iterator[iter_index]
            self._push_frame(state, frame.extra["body"], frame.env)
        else:
            self._pop_frame(state, None)

    async def _step_set_value(self, state: EvaluatorState, frame: EvalFrame):
        """Handle set after value evaluated."""
        value = frame.results[-1]
        frame.env[frame.extra["var_name"]] = value
        self._pop_frame(state, value)

    async def _step_let_bindings(self, state: EvaluatorState, frame: EvalFrame):
        """Handle let bindings."""
        bindings = frame.extra["bindings"]
        local_env = frame.extra["local_env"]

        binding_name = bindings[frame.index][0].value
        local_env[binding_name] = frame.results[-1]
        frame.index += 1

        if frame.index < len(bindings):
            self._push_frame(state, bindings[frame.index][1], local_env)
        else:
            frame.phase = "let_body"
            body = frame.extra["body"]
            frame.index = 0
            frame.results = []
            if body:
                self._push_frame(state, body[0], local_env)
            else:
                self._pop_frame(state, None)

    async def _step_let_body(self, state: EvaluatorState, frame: EvalFrame):
        """Handle let body."""
        body = frame.extra["body"]
        local_env = frame.extra["local_env"]
        frame.index += 1

        if frame.index < len(body):
            self._push_frame(state, body[frame.index], local_env)
        else:
            result = frame.results[-1] if frame.results else None
            self._pop_frame(state, result)

    async def _step_eval_inner(self, state: EvaluatorState, frame: EvalFrame):
        """Handle eval - evaluate the resulting code."""
        code = frame.results[-1]
        state.stack.pop()
        self._push_frame(state, code, frame.env)

    async def _step_return_value(self, state: EvaluatorState, frame: EvalFrame):
        """Handle return - unwind stack."""
        value = frame.results[-1]
        state.stack.pop()

        while state.stack:
            top = state.stack[-1]
            if top.phase in ("apply",):
                state.stack.pop()
                break
            state.stack.pop()

        if state.stack:
            state.stack[-1].results.append(value)
        else:
            state.result = value
            state.done = True

    async def _step_super_args(self, state: EvaluatorState, frame: EvalFrame):
        """Handle super call arguments."""
        remaining = frame.extra["remaining_args"]

        if frame.index < len(remaining):
            frame.index += 1
            self._push_frame(state, remaining[frame.index - 1], frame.env)
        else:
            self_obj = frame.results[0]
            method_args = frame.results[1:]
            method_name = frame.extra["method_name"]
            result = self.built_in_callbacks["send"](
                self_obj, method_name, *method_args, super=True
            )
            if hasattr(result, "__await__"):
                result = await result
            self._pop_frame(state, result)

    async def _step_await_result(self, state: EvaluatorState, frame: EvalFrame):
        """Handle await - if result is awaitable, await it."""
        result = frame.results[-1]
        if hasattr(result, "__await__"):
            result = await result
        self._pop_frame(state, result)

    async def _handle_defclass(
        self, state: EvaluatorState, frame: EvalFrame, args: list
    ):
        """Handle defclass (simplified version for async)."""
        # Similar to sync version - creates class with closures for methods
        name = args[0].value
        rest = args[1:]
        env = frame.env

        super_cls_dict = None
        methods_start = 0

        if rest and isinstance(rest[0], Symbol):
            super_constructor = self._lookup_symbol(rest[0].value, env, state)
            super_cls_dict = getattr(super_constructor, "_cls_dict", None)
            methods_start = 1
        elif (
            rest
            and isinstance(rest[0], list)
            and rest[0]
            and isinstance(rest[0][0], Symbol)
        ):
            first = rest[0]
            if len(first) == 1 and isinstance(first[0], Symbol):
                super_constructor = self._lookup_symbol(first[0].value, env, state)
                super_cls_dict = getattr(super_constructor, "_cls_dict", None)
                methods_start = 1

        methods = rest[methods_start:]
        cls = self.built_in_callbacks["dict"]()
        if super_cls_dict is not None:
            self.built_in_callbacks["set-attr"](cls, "__super__", super_cls_dict)

        evaluator = self

        if "init" not in [m[0].value for m in methods if isinstance(m, list) and m]:

            async def default_init(
                self_inst, *init_args, super_cls_dict=super_cls_dict
            ):
                if super_cls_dict:
                    super_init = evaluator.built_in_callbacks["get-attr"](
                        super_cls_dict, "init"
                    )
                    result = super_init(self_inst, *init_args)
                    if hasattr(result, "__await__"):
                        await result
                return self_inst

            self.built_in_callbacks["set-attr"](cls, "init", default_init)

        if "finalize" not in [m[0].value for m in methods if isinstance(m, list) and m]:

            async def default_finalize(self_inst, super_cls_dict=super_cls_dict):
                if super_cls_dict:
                    super_fin = evaluator.built_in_callbacks["get-attr"](
                        super_cls_dict, "finalize"
                    )
                    result = super_fin(self_inst)
                    if hasattr(result, "__await__"):
                        await result
                return None

            self.built_in_callbacks["set-attr"](cls, "finalize", default_finalize)

        for method in methods:
            if isinstance(method, list) and method:
                method_name = method[0].value
                method_params = method[1]
                if isinstance(method_params, Symbol) and method_params.value == "nil":
                    method_params = []
                method_body = list(method[2:])
                env_snapshot = self._capture_env(env)
                closure = Closure(
                    params=method_params, body=method_body, env_snapshot=env_snapshot
                )

                def make_async_method_wrapper(closure=closure):
                    async def method_wrapper(self_inst, *args):
                        temp_state = EvaluatorState(
                            stack=[],
                            root_expr=state.root_expr,
                            global_env=state.global_env,
                            user_macros=state.user_macros,
                        )
                        local_env = {"__outer__": closure.env_snapshot}
                        params = closure.params
                        all_args = (self_inst,) + args

                        if isinstance(params, list) and len(params) > 0:
                            if (
                                isinstance(params[0], Symbol)
                                and params[0].value == "&rest"
                            ):
                                local_env[params[1].value] = list(all_args)
                            else:
                                for param, arg in zip(params, all_args):
                                    param_name = (
                                        param.value
                                        if isinstance(param, Symbol)
                                        else param
                                    )
                                    local_env[param_name] = arg

                        body = closure.body
                        if len(body) == 1:
                            temp_state.stack.append(
                                EvalFrame(expr=body[0], env=local_env)
                            )
                        else:
                            temp_state.stack.append(
                                EvalFrame(expr=[Symbol("begin")] + body, env=local_env)
                            )

                        return await evaluator.run(temp_state)

                    return method_wrapper

                self.built_in_callbacks["set-attr"](
                    cls, method_name, make_async_method_wrapper()
                )

        async def constructor(*init_args, cls_ref=cls):
            self_inst = evaluator.built_in_callbacks["dict"]()
            evaluator.built_in_callbacks["set-attr"](self_inst, "__class__", cls_ref)
            init_func = evaluator.built_in_callbacks["get-attr"](cls_ref, "init")
            result = init_func(self_inst, *init_args)
            if hasattr(result, "__await__"):
                await result
            return self_inst

        constructor._cls_dict = cls
        env[name] = constructor
        self._pop_frame(state, constructor)

    # _lookup_symbol() and _substitute() are inherited from SymbolLookupMixin

    def _capture_env(self, env: dict) -> dict:
        """Capture environment for closure."""
        if env is None:
            return {}

        result = {}
        for key, value in env.items():
            if key == "__outer__":
                result["__outer__"] = self._capture_env(value)
            else:
                if isinstance(value, (int, float, str, bool, type(None))):
                    result[key] = value
                elif isinstance(value, list):
                    result[key] = copy.deepcopy(value)
                elif isinstance(value, dict):
                    result[key] = copy.deepcopy(value)
                elif isinstance(value, Closure):
                    result[key] = value
                else:
                    result[key] = value
        return result


BUILT_IN_SOURCES = {
    "+": """
def func(*args):
    res = 0
    for a in args:
        if isinstance(a, list):
            for item in a:
                res += item
        else:
            res += a
    return res
""",
    "-": """
def func(*args):
    if len(args) == 0:
        return 0
    if len(args) == 1:
        return -args[0]
    res = args[0]
    for a in args[1:]:
        res -= a
    return res
""",
    "*": """
def func(*args):
    res = 1
    for a in args:
        if isinstance(a, list):
            for item in a:
                res *= item
        else:
            res *= a
    return res
""",
    "/": """
def func(*args):
    if len(args) == 0:
        return 1
    if len(args) == 1:
        return 1 / args[0]
    res = args[0]
    for a in args[1:]:
        res /= a
    return res
""",
    "%": """
def func(a, b):
    return a % b
""",
    "<": """
def func(a, b):
    return a < b
""",
    ">": """
def func(a, b):
    return a > b
""",
    "<=": """
def func(a, b):
    return a <= b
""",
    ">=": """
def func(a, b):
    return a >= b
""",
    "=": """
def func(a, b):
    return a == b
""",
    "!=": """
def func(a, b):
    return a != b
""",
    "str-concat": """
def func(*args):
    res = ''
    for a in args:
        res += str(a)
    return res
""",
    "str": """
def func(x):
    return str(x)
""",
    "list": """
def func(*args):
    res = []
    for a in args:
        res = res + [a]
    return res
""",
    "dict": """
def func(*args):
    res = {}
    i = 0
    while i < len(args):
        res[args[i]] = args[i+1]
        i += 2
    return res
""",
    "car": """
def func(lst):
    return lst[0]
""",
    "cdr": """
def func(lst):
    return lst[1:]
""",
    "cons": """
def func(x, lst):
    return [x] + lst
""",
    "nth": """
def func(lst, index):
    return lst[index]
""",
    "set-nth": """
def func(lst, index, val):
    lst[index] = val
    return val
""",
    "length": """
def func(lst):
    return len(lst)
""",
    "append": """
def func(lst, item):
    lst.append(item)
    return lst
""",
    "slice": """
def func(lst, start, end=None):
    if end is None:
        return lst[start:]
    return lst[start:end]
""",
    "del-nth": """
def func(lst, index):
    val = lst[index]
    del lst[index]
    return val
""",
    "apply": """
def func(fnc, args):
    return fnc(*args)
""",
    "get-attr": """
def func(obj, attr):
    try:
        return obj[attr]
    except TypeError:
        return getattr(obj, attr)
""",
    "set-attr": """
def func(obj, attr, val):
    try:
        obj[attr] = val
    except TypeError:
        setattr(obj, attr, val)
    return val
""",
    "del-attr": """
def func(obj, attr):
    try:
        val = obj[attr]
        del obj[attr]
        return val
    except TypeError:
        val = getattr(obj, attr)
        delattr(obj, attr)
        return val
""",
    "send": """
def func(obj, method, *args, **kwargs):
    try:
        super_flag = kwargs.get('super', False)
        cls = obj['__class__']['__super__'] if super_flag else obj['__class__']
        while cls is not None:
            if method in cls:
                return cls[method](obj, *args)
            cls = cls.get('__super__', None)
        raise AttributeError(f"Method {method} not found")
    except TypeError:
        m = getattr(obj, method)
        if callable(m):
            return m(*args)
        raise AttributeError(f"Method {method} not found")
""",
}


def load_restricted_functions(sources: dict) -> dict:
    """
    Compile and load built-in functions from Python source strings under RestrictedPython for safety.
    Used for built-in primitives like arithmetic or list ops.
    """
    functions = {}
    for name, source in sources.items():
        byte_code = compile_restricted(source, f"<{name}>", "exec")
        env = safe_globals.copy()
        env["sum"] = sum
        env["map"] = map
        env["str"] = str
        env["list"] = list
        env["dict"] = dict
        env["len"] = len
        env["getattr"] = getattr
        env["setattr"] = setattr
        env["callable"] = callable
        env["TypeError"] = TypeError
        env["AttributeError"] = AttributeError
        env["KeyError"] = KeyError
        env["_getitem_"] = lambda o, k: o[k]
        env["_getiter_"] = lambda o: iter(o)
        env["_setitem_"] = lambda o, k, v: operator.setitem(o, k, v)

        def _inplacevar_(op, x, val):
            op_map = {
                "+=": operator.add,
                "-=": operator.sub,
                "*=": operator.mul,
                "/=": operator.truediv,
                "//=": operator.floordiv,
                "%=": operator.mod,
                "**=": operator.pow,
                "&=": operator.and_,
                "|=": operator.or_,
                "^=": operator.xor,
                "<<=": operator.lshift,
                ">>=": operator.rshift,
            }
            if op in op_map:
                return op_map[op](x, val)
            return op(x, val)

        env["_inplacevar_"] = _inplacevar_
        env["_write_"] = lambda o: o
        env["_apply_"] = lambda f, *a, **kw: f(*a, **kw)
        env["reduce"] = reduce
        exec(byte_code, env)
        functions[name] = env["func"]
    return functions
