# CFOS Scripting Language Documentation

## Overview

The CFOS (Crypto Financial Operating System) Scripting Language is a compact, S-expression-based domain-specific language (DSL) designed for defining custom workflows like liquidity routing, exchange configurations, and automated trades. It provides a secure, sandboxed execution environment with Python interoperability.

## Quick Start

```python
from txwtf.cfos.script import CFOSScriptEvaluator, Symbol

# Create an evaluator (optionally pass custom callbacks/macros)
evaluator = CFOSScriptEvaluator(
    # cfos_callback_sources={...},  # Optional: custom S-expr callbacks
    # cfos_macro_sources={...},     # Optional: custom S-expr macros
)

# Parse and evaluate a script
script = '(+ 1 2 3)'
expr = evaluator.parse(script)
result = evaluator.evaluate(expr)  # Returns 6

# Evaluate with a timeout (raises EvaluationTimeout if exceeded)
result = evaluator.evaluate(expr, timeout=5.0)

# Access evaluation statistics
stats = evaluator.get_stats()
print(f"Steps: {stats.get_step_count()}, Elapsed: {stats.get_elapsed_time()}s")
```

### Async Evaluation

For concurrent script execution and async I/O operations:

```python
import asyncio
from txwtf.cfos.script import AsyncCFOSScriptEvaluator

async def main():
    # Create async evaluator with optional async callbacks
    evaluator = AsyncCFOSScriptEvaluator(
        async_callbacks={
            'fetch': my_async_fetch_function,  # Custom async I/O
        }
    )
    
    # Evaluate scripts asynchronously
    result = await evaluator.evaluate_script('(+ 1 2 3)')
    
    # Evaluate with a timeout
    result = await evaluator.evaluate_script('(+ 1 2 3)', timeout=5.0)
    
    # Run multiple scripts concurrently
    results = await asyncio.gather(
        evaluator.evaluate_script('(+ 1 2)'),
        evaluator.evaluate_script('(* 3 4)'),
    )

asyncio.run(main())
```

## S-Expression Syntax and Parsing

CFOS programs are written as S-expressions (symbolic expressions), a notation where both code and data are represented as nested lists. The parser converts text into Python list structures that the evaluator can execute.

### Basic Parsing

| S-Expression | Parsed Structure |
|--------------|------------------|
| `(add 1 2)` | `[Symbol('add'), 1, 2]` |
| `(foo "bar")` | `[Symbol('foo'), 'bar']` |
| `(a (b c))` | `[Symbol('a'), [Symbol('b'), Symbol('c')]]` |

### Data Types

| Type | Example | Parsed As |
|------|---------|-----------|
| Integer | `42` | `42` |
| Float | `3.14` | `3.14` |
| String | `"hello"` | `'hello'` |
| Symbol | `foo` | `Symbol('foo')` |
| Boolean true | `t` | `Symbol('t')` → evaluates to `True` |
| Boolean false/nil | `nil` | `Symbol('nil')` → evaluates to `None` |
| Empty list | `()` | `Symbol('nil')` |

### Parsing Example

```python
evaluator = CFOSScriptEvaluator()

# Simple expression
script = '(add-liquidity "pool1" 100)'
parsed = evaluator.parse(script)
# Result: [Symbol('add-liquidity'), 'pool1', 100]

# Nested expression
script = '(add-liquidity (fetch-pool "ETH-USD") 50)'
parsed = evaluator.parse(script)
# Result: [Symbol('add-liquidity'), [Symbol('fetch-pool'), 'ETH-USD'], 50]
```

## Evaluation Model

The evaluator recursively processes the parsed list structure:

1. **Symbols** are looked up in the environment chain
2. **Literals** (numbers, strings) return themselves
3. **Lists** are evaluated as function calls:
   - First element is the operator/function name
   - Remaining elements are arguments
   - Arguments are evaluated before calling (except for special forms)

### Environment and Scoping

CFOS uses lexical scoping with an environment chain. Each scope has an `__outer__` reference to its parent scope.

```
(begin
  (set x 10)              ; x=10 in global env
  (let ((y 20))           ; y=20 in local env, __outer__ → global
    (+ x y)))             ; x found via __outer__, y found locally
; Result: 30
```

## Special Forms

Special forms have custom evaluation rules (arguments are not automatically evaluated).

### `if` - Conditional

```lisp
(if condition then-expr else-expr)
```

```lisp
(if (< x 10) "small" "large")
```

### `begin` - Sequential Execution

Evaluates expressions in order, returns the last result.

```lisp
(begin
  (set a 1)
  (set b 2)
  (+ a b))
; Result: 3
```

### `set` - Variable Assignment

Creates or updates a variable in the current local scope.

```lisp
(set x 42)
(set name "Alice")
```

### `let` - Local Bindings

Creates a new scope with local variable bindings.

```lisp
(let ((x 10) (y 20))
  (+ x y))
; Result: 30
```

### `while` - Loop

```lisp
(begin
  (set i 0)
  (while (< i 5)
    (set i (+ i 1)))
  i)
; Result: 5
```

### `for` - Iteration

```lisp
(begin
  (set sum 0)
  (for x (list 1 2 3)
    (set sum (+ sum x)))
  sum)
; Result: 6
```

### `lambda` - Anonymous Functions

```lisp
; Fixed arguments
(lambda (a b) (+ a b))

; Variadic arguments
(lambda (&rest args) (+ args))

; Multiple body expressions
(lambda (x)
  (set temp (* x 2))
  temp)
```

### `return` - Early Return

```lisp
(lambda (x)
  (if (< x 0)
    (return 0))
  (* x 2))
```

### `quote` - Prevent Evaluation

Returns the expression unevaluated.

```lisp
(quote (a b c))
; Result: [Symbol('a'), Symbol('b'), Symbol('c')]
```

### `root` - Access Root Expression

Returns the root code list passed to the initial `evaluate()` call. This allows the program to read and modify its own code structure during execution.

```lisp
(begin
  (set r (root))        ; Get the root expression
  (set-nth r 2 42)      ; Modify element at index 2
  (nth r 2))            ; Read the modified value
; Result: 42
```

This enables live code modification and self-modifying programs.

### `eval` - Evaluate Code Structure

Evaluates a code structure (list of symbols). Useful for evaluating macro results or dynamically built code.

```lisp
(set code (quote (+ 1 2 3)))
(eval code)
; Result: 6
```

## Defining Functions with `defun`

```lisp
(defun function-name (parameters...) body...)
```

### Example

```lisp
(begin
  (defun double (x) (* x 2))
  (double 21))
; Result: 42.0
```

### Accessing Defined Functions from Python

```python
evaluator = CFOSScriptEvaluator()
expr = evaluator.parse('(defun add-fee (amount) (* amount 1.05))')
env = {}
evaluator.evaluate(expr, env)

# The function is now in env
py_func = env['add-fee']
result = py_func(100)  # Returns 105.0
```

## Defining Macros with `defmacro`

Macros perform **syntactic substitution**: they substitute their unevaluated arguments into a template and return the resulting code structure **without evaluating it**. Use `eval` to execute the returned code.

```lisp
(defmacro macro-name (parameters...) body-template)
```

### How Macros Work

1. When a macro is invoked, arguments are passed as-is (not evaluated)
2. Parameters in the body template are replaced with the corresponding arguments
3. The substituted code is **returned** (not evaluated)
4. Use `(eval ...)` to evaluate the returned code

### Example: `when` Macro

```lisp
(begin
  ; Define a 'when' macro (like if without else)
  (defmacro when (cond body)
    (if cond body nil))
  
  (set x 10)
  (eval (when (> x 5) (+ x 100))))
; Result: 110
```

When `(when (> x 5) (+ x 100))` is called:
1. `cond` is substituted with `[Symbol('>'), Symbol('x'), 5]`
2. `body` is substituted with `[Symbol('+'), Symbol('x'), 100]`
3. Macro returns `[Symbol('if'), [Symbol('>'), ...], [Symbol('+'), ...], Symbol('nil')]`
4. `eval` then evaluates this code structure

### Macros Return Code, Not Values

```lisp
(defmacro add-one (x)
  (+ x 1))

(add-one 5)
; Result: [Symbol('+'), 5, 1]  ; Returns code, not 6!

(eval (add-one 5))
; Result: 6  ; Now it's evaluated
```

### Example: `unless` Macro

```lisp
(defmacro unless (cond body)
  (if cond nil body))

(set x 3)
(eval (unless (> x 5) "x is small"))
; Result: "x is small"
```

### Example: Variable Swap Macro

```lisp
(defmacro swap (a b)
  (begin
    (set temp a)
    (set a b)
    (set b temp)))

(set x 1)
(set y 2)
(eval (swap x y))
(list x y)
; Result: [2, 1]
```

### Storing and Evaluating Code Later

Macros can generate code that's stored and evaluated at a later time:

```lisp
(defmacro make-adder (n)
  (+ x n))

(set add-5-code (make-adder 5))  ; Store the code
(set x 10)
(eval add-5-code)                 ; Evaluate later
; Result: 15
```

### Macro vs Function

| Aspect | Function | Macro |
|--------|----------|-------|
| Arguments | Evaluated before call | Substituted unevaluated |
| Returns | A computed value | Code structure (unevaluated) |
| Execution | Automatic | Requires explicit `eval` |
| Use case | Computation | Code generation/transformation |

### Tips for Writing Macros

1. The macro body is a **template** - parameters are directly substituted
2. No need for `(list ...)` or `(quote ...)` - just write the code structure directly
3. Use `eval` to execute the generated code
4. Store macro results in variables for delayed evaluation

## The `eval` Special Form

`eval` evaluates a code structure (list of symbols and values) as CFOS code.

```lisp
(eval expression)
```

### Uses for `eval`

#### 1. Evaluate Macro Results

```lisp
(defmacro double (x) (* x 2))
(eval (double 21))
; Result: 42.0
```

#### 2. Evaluate Quoted Code

```lisp
(set code (quote (+ 1 2 3)))
(eval code)
; Result: 6
```

#### 3. Build and Execute Dynamic Code

```lisp
(set op (quote +))
(set code (list op 10 20 30))
(eval code)
; Result: 60
```

## Built-in Functions

### Arithmetic

| Function | Description | Example |
|----------|-------------|---------|
| `+` | Addition (handles lists) | `(+ 1 2 3)` → `6` |
| `-` | Subtraction (or negation with 1 arg) | `(- 10 3 2)` → `5`, `(- 5)` → `-5` |
| `*` | Multiplication (handles lists) | `(* 2 3 4)` → `24` |
| `/` | Division | `(/ 20 4 2)` → `2.5` |
| `%` | Modulo | `(% 10 3)` → `1` |

### Comparison

| Function | Description | Example |
|----------|-------------|---------|
| `<` | Less than | `(< 1 2)` → `True` |
| `>` | Greater than | `(> 2 1)` → `True` |
| `<=` | Less than or equal | `(<= 1 1)` → `True` |
| `>=` | Greater than or equal | `(>= 2 1)` → `True` |
| `=` | Equality | `(= 1 1)` → `True` |
| `!=` | Not equal | `(!= 1 2)` → `True` |

### String Operations

| Function | Description | Example |
|----------|-------------|---------|
| `str` | Convert to string | `(str 42)` → `"42"` |
| `str-concat` | Concatenate strings | `(str-concat "a" "b")` → `"ab"` |

### List Operations

| Function | Description | Example |
|----------|-------------|---------|
| `list` | Create a list | `(list 1 2 3)` → `[1, 2, 3]` |
| `car` | First element (Lisp-style) | `(car (list 1 2 3))` → `1` |
| `cdr` | Rest of list (Lisp-style) | `(cdr (list 1 2 3))` → `[2, 3]` |
| `cons` | Prepend to list (Lisp-style) | `(cons 0 (list 1 2))` → `[0, 1, 2]` |
| `nth` | Get element at index | `(nth (list 10 20 30) 1)` → `20` |
| `set-nth` | Set element at index (mutates list) | `(set-nth lst 0 99)` → `99` |
| `del-nth` | Delete element at index (mutates list, returns deleted value) | `(del-nth lst 1)` → deleted value |
| `length` | Get list length | `(length (list 1 2 3))` → `3` |
| `append` | Append item to list (mutates list) | `(append lst 4)` → `[..., 4]` |
| `slice` | Get sublist | `(slice lst 1 3)` → `[lst[1], lst[2]]` |

### Dictionary Operations

| Function | Description | Example |
|----------|-------------|---------|
| `dict` | Create a dict (empty or with key-value pairs) | `(dict)` → `{}`, `(dict "a" 1)` → `{'a': 1}` |
| `del-attr` | Delete key from dict (returns deleted value) | `(del-attr d "key")` → deleted value |

### Object/Attribute Access

| Function | Description | Example |
|----------|-------------|---------|
| `get-attr` | Get attribute/key | `(get-attr obj "key")` |
| `set-attr` | Set attribute/key | `(set-attr obj "key" value)` |
| `send` | Call method | `(send obj "method" arg1 arg2)` |
| `apply` | Apply function to args | `(apply func (list 1 2 3))` |

## Object-Oriented Programming with `defclass`

### Basic Class Definition

```lisp
(defclass ClassName
  (method-name (params...) body...)
  ...)
```

### Example: Simple Class

```lisp
(begin
  (defclass Counter
    (init (self initial)
      (set-attr self "count" initial))
    (increment (self)
      (set-attr self "count" (+ (get-attr self "count") 1)))
    (get-count (self)
      (get-attr self "count")))
  
  (set c (Counter 10))
  (send c "increment")
  (send c "get-count"))
; Result: 11
```

### Default Methods

Classes automatically get default `init` and `finalize` methods if not provided:

```lisp
(defclass SimpleClass)
; Has default init and finalize
```

### Inheritance

Specify parent class as the first argument after the class name:

```lisp
(begin
  (defclass Base
    (init (self initial)
      (set-attr self "balance" initial))
    (add (self amount)
      (set-attr self "balance" (+ (get-attr self "balance") amount))))
  
  (defclass Child Base
    (add (self amount)
      (super self "add" (* amount 0.5))))  ; Call parent method
  
  (set inst (Child 100))
  (send inst "add" 100)
  (get-attr inst "balance"))
; Result: 150.0  (100 + 100*0.5)
```

### Chaining Parent `init`

```lisp
(begin
  (defclass Base
    (init (self)
      (set-attr self "base" "initialized")))
  
  (defclass Child Base
    (init (self)
      (super self "init")  ; Call parent init
      (set-attr self "child" "initialized")))
  
  (set inst (Child))
  (list (get-attr inst "base") (get-attr inst "child")))
; Result: ["initialized", "initialized"]
```

## Python Interoperability

### Passing Python Functions to CFOS

```python
def py_double(n):
    return n * 2

env = {'py_double': py_double}
evaluator = CFOSScriptEvaluator()
expr = evaluator.parse('(py_double 21)')
result = evaluator.evaluate(expr, env)
# Result: 42
```

### Passing Python Classes to CFOS

```python
class PyTestClass:
    def __init__(self, val):
        self.val = val
    def getVal(self):
        return self.val

env = {'PyTestClass': PyTestClass}
evaluator = CFOSScriptEvaluator()
expr = evaluator.parse('(begin (set inst (PyTestClass 42)) (get-attr inst "val"))')
result = evaluator.evaluate(expr, env)
# Result: 42
```

### Passing Python Instances to CFOS

```python
class PyInstClass:
    def __init__(self, val):
        self.val = val
    def getVal(self):
        return self.val

py_inst = PyInstClass(99)
env = {'py_inst': py_inst}
evaluator = CFOSScriptEvaluator()

# Access attribute
expr = evaluator.parse('(get-attr py_inst "val")')
result = evaluator.evaluate(expr, env)  # 99

# Call method
expr = evaluator.parse('(send py_inst "getVal")')
result = evaluator.evaluate(expr, env)  # 99
```

### Returning CFOS Objects to Python with `wrap_to_py`

The `wrap_to_py` method converts CFOS classes and instances to Python objects with dot notation access.

#### Wrapping a Class

```python
evaluator = CFOSScriptEvaluator()
expr = evaluator.parse('''
  (defclass PyClass
    (init (self initial)
      (set-attr self "balance" initial))
    (add (self amount)
      (set-attr self "balance" (+ (get-attr self "balance") amount))))
''')
env = {}
evaluator.evaluate(expr, env)

# Wrap the class constructor
py_class = evaluator.wrap_to_py(env['PyClass'])

# Use it like a Python class
py_inst = py_class(100)
print(py_inst.balance)  # 100
py_inst.add(50)
print(py_inst.balance)  # 150
```

#### Wrapping an Instance

```python
evaluator = CFOSScriptEvaluator()
expr = evaluator.parse('''
  (begin
    (defclass InstClass
      (init (self val) (set-attr self "val" val))
      (getVal (self) (get-attr self "val")))
    (InstClass 99))
''')
dsl_inst = evaluator.evaluate(expr)

# Wrap the instance
py_inst = evaluator.wrap_to_py(dsl_inst)
print(py_inst.val)       # 99
print(py_inst.getVal())  # 99
```

#### Inheritance Works with Wrapped Classes

```python
evaluator = CFOSScriptEvaluator()
expr = evaluator.parse('''
  (begin
    (defclass Base
      (method (self) 10))
    (defclass Child Base
      (method (self) (+ (super self "method") 20))))
''')
env = {}
evaluator.evaluate(expr, env)

child_class = evaluator.wrap_to_py(env['Child'])
child_inst = child_class()
print(child_inst.method())  # 30
```

## Custom Callbacks and Macros

The `CFOSScriptEvaluator` constructor accepts optional `cfos_callback_sources` and `cfos_macro_sources` parameters to define custom S-expression-based functions and macros.

### Custom Callbacks

Pass a dictionary of S-expression lambda definitions as `cfos_callback_sources`:

```python
my_callbacks = {
    'greet': """
(lambda (name)
  (str-concat "Hello, " name "!"))
""",
    'double': """
(lambda (x)
  (* x 2))
""",
}

evaluator = CFOSScriptEvaluator(cfos_callback_sources=my_callbacks)
result = evaluator.evaluate(evaluator.parse('(greet "World")'))
# Result: "Hello, World!"
```

### Custom Lambda-Based Macros

Pass a dictionary of S-expression lambda definitions as `cfos_macro_sources`. These macros receive unevaluated arguments and return code that is **automatically evaluated**:

```python
my_macros = {
    'when': """
(lambda (cond body)
  (list (quote if) cond body nil))
""",
}

evaluator = CFOSScriptEvaluator(cfos_macro_sources=my_macros)
result = evaluator.evaluate(evaluator.parse('(when t (+ 1 2))'))
# Result: 3
```

### Comparison: Constructor Macros vs defmacro

| Feature | Constructor Macros (`cfos_macro_sources`) | User-Defined (`defmacro`) |
|---------|-------------------------------------------|---------------------------|
| Definition | Lambda that returns code | Template with substitution |
| Invocation | Auto-evaluated | Returns code, needs `eval` |
| Scope | Available at evaluator creation | Defined at runtime |
| Use case | System-level transforms | Dynamic code generation |

## Async Script Evaluation

The `AsyncCFOSScriptEvaluator` class provides async/await support for concurrent script execution and async I/O operations.

### Basic Usage

```python
import asyncio
from txwtf.cfos.script import AsyncCFOSScriptEvaluator

async def main():
    evaluator = AsyncCFOSScriptEvaluator()
    
    # Convenience method to parse and evaluate in one call
    result = await evaluator.evaluate_script('(+ 1 2 3)')
    print(result)  # 6
    
    # Or parse separately
    expr = evaluator.parse('(* 4 5)')
    result = await evaluator.evaluate(expr)

asyncio.run(main())
```

### Concurrent Execution

Run multiple scripts concurrently using `asyncio.gather`:

```python
async def run_concurrent():
    evaluator = AsyncCFOSScriptEvaluator()
    
    results = await asyncio.gather(
        evaluator.evaluate_script('(+ 1 2)'),
        evaluator.evaluate_script('(* 3 4)'),
        evaluator.evaluate_script('(length (list 1 2 3 4 5))'),
    )
    # results = [3, 12, 5]
```

### Async Callbacks for I/O Operations

Register async functions for I/O operations like file reading, URL fetching, etc.:

```python
import aiohttp

async def async_fetch_url(url):
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            return await response.text()

async def async_read_file(path):
    import aiofiles
    async with aiofiles.open(path, 'r') as f:
        return await f.read()

evaluator = AsyncCFOSScriptEvaluator(
    async_callbacks={
        'fetch-url': async_fetch_url,
        'read-file': async_read_file,
    }
)

# Use in scripts
result = await evaluator.evaluate_script('(fetch-url "https://api.example.com/data")')
```

### All Features Supported

The async evaluator supports all the same features as the synchronous version:
- Special forms (`if`, `begin`, `while`, `for`, `let`, `lambda`, `return`, etc.)
- `defun`, `defclass`, `defmacro`
- All built-in functions
- Closures and lexical scoping
- Python interoperability

## Closures and Lexical Scoping

CFOS supports closures that capture their defining environment:

```lisp
(begin
  (let ((outer 100))
    (set make-adder
      (lambda (n)
        (lambda () (+ outer n))))
    (set add-50 (make-adder 50))
    (add-50)))
; Result: 150
```

### Scoping Rules

1. **Reading**: Variables are looked up through the scope chain
2. **Writing**: `set` creates/updates in the **current local scope** only
3. **Closures**: Capture their defining scope, not the calling scope

```lisp
(begin
  (set x 10)
  (let ((f (lambda () (set x 20))))
    (f)
    x))
; Result: 10  ; Lambda's set created a local x, didn't modify outer x
```

## Security

All built-in functions run under RestrictedPython, preventing:
- File system access
- Network operations
- Arbitrary code execution
- Access to dangerous Python builtins

## Thread and Coroutine Safety

Both evaluators are internally protected by mutex locks. You can safely share a single evaluator instance across multiple threads or coroutines without external locking.

### Sync Evaluator - Thread Safe

```python
import threading
from txwtf.cfos.script import CFOSScriptEvaluator

evaluator = CFOSScriptEvaluator()
results = []

def worker(idx):
    # No external lock needed - evaluator is internally thread-safe
    script = f'(+ 1 {idx})'
    result = evaluator.evaluate(evaluator.parse(script))
    results.append((idx, result))

threads = [threading.Thread(target=worker, args=(i,)) for i in range(100)]
for t in threads:
    t.start()
for t in threads:
    t.join()

# All 100 evaluations complete correctly
assert len(results) == 100
```

### Async Evaluator - Coroutine Safe

```python
import asyncio
from txwtf.cfos.script import AsyncCFOSScriptEvaluator

async def run_concurrent():
    evaluator = AsyncCFOSScriptEvaluator()
    
    async def worker(idx):
        # No external lock needed - evaluator is internally coroutine-safe
        return await evaluator.evaluate_script(f'(+ 1 {idx})')
    
    # Run 100 concurrent evaluations
    tasks = [worker(i) for i in range(100)]
    results = await asyncio.gather(*tasks)
    
    # All 100 evaluations complete correctly
    return results
```

**Note:** While evaluators are thread/coroutine-safe, concurrent calls are serialized internally. For maximum parallelism with independent scripts, use separate evaluator instances.

## Interruption and Timeouts

Both sync and async evaluators support interruption and timeouts for controlling long-running scripts.

### Timeout Parameter

Pass a `timeout` parameter (in seconds) to limit evaluation time:

```python
from txwtf.cfos.script import CFOSScriptEvaluator, EvaluationTimeout

evaluator = CFOSScriptEvaluator()

try:
    # Will raise EvaluationTimeout if script takes longer than 5 seconds
    result = evaluator.evaluate(evaluator.parse('(some-long-script)'), timeout=5.0)
except EvaluationTimeout:
    print("Script took too long!")
```

For async:

```python
from txwtf.cfos.script import AsyncCFOSScriptEvaluator, EvaluationTimeout

evaluator = AsyncCFOSScriptEvaluator()

try:
    result = await evaluator.evaluate_script('(some-long-script)', timeout=5.0)
except EvaluationTimeout:
    print("Script took too long!")
```

### Manual Interruption

Interrupt a running evaluation from another thread or coroutine:

```python
import threading
from txwtf.cfos.script import CFOSScriptEvaluator, EvaluationInterrupted

evaluator = CFOSScriptEvaluator()

def run_script():
    try:
        result = evaluator.evaluate(evaluator.parse('(while t (set x 1))'))
    except EvaluationInterrupted:
        print("Script was interrupted")

# Start evaluation in a thread
thread = threading.Thread(target=run_script)
thread.start()

# Interrupt from main thread
time.sleep(0.1)
evaluator.interrupt()
thread.join()

# Reset for future evaluations
evaluator.reset_interrupt()
```

For async:

```python
import asyncio
from txwtf.cfos.script import AsyncCFOSScriptEvaluator, EvaluationInterrupted

evaluator = AsyncCFOSScriptEvaluator()

async def run_and_interrupt():
    async def run_script():
        try:
            await evaluator.evaluate_script('(while t (set x 1))')
        except EvaluationInterrupted:
            print("Script was interrupted")
    
    async def interrupt_later():
        await asyncio.sleep(0.1)
        evaluator.interrupt()
    
    await asyncio.gather(run_script(), interrupt_later())
    evaluator.reset_interrupt()
```

### Pause and Resume

Pause a running evaluation to temporarily suspend execution, then resume later:

```python
import threading
from txwtf.cfos.script import CFOSScriptEvaluator

evaluator = CFOSScriptEvaluator()

def run_script():
    result = evaluator.evaluate(evaluator.parse('(begin (set x 0) (while (< x 100) (set x (+ x 1))) x)'))
    print(f"Result: {result}")

# Start evaluation in a thread
thread = threading.Thread(target=run_script)
thread.start()

# Pause from main thread
time.sleep(0.01)
evaluator.pause()
print(f"Is paused: {evaluator.is_paused()}")  # True

# Do other work...
time.sleep(0.1)

# Resume
evaluator.resume()
thread.join()
```

For async:

```python
import asyncio
from txwtf.cfos.script import AsyncCFOSScriptEvaluator

evaluator = AsyncCFOSScriptEvaluator()

async def run_with_pause():
    async def run_script():
        return await evaluator.evaluate_script('(begin (set x 0) (while (< x 100) (set x (+ x 1))) x)')
    
    async def pause_and_resume():
        await asyncio.sleep(0.01)
        evaluator.pause()
        await asyncio.sleep(0.05)
        evaluator.resume()
    
    result, _ = await asyncio.gather(run_script(), pause_and_resume())
    return result
```

### Pause/Resume Methods

| Method | Description |
|--------|-------------|
| `pause()` | Pause evaluation at the next check point |
| `resume()` | Resume a paused evaluation |
| `is_paused()` | Check if evaluator is currently paused |

## Evaluation Statistics

All evaluators track execution statistics that can be accessed thread-safely during or after evaluation. This is useful for monitoring, debugging, and performance analysis.

### Accessing Statistics

```python
from txwtf.cfos.script import CFOSScriptEvaluator

evaluator = CFOSScriptEvaluator()
result = evaluator.evaluate(evaluator.parse('(+ 1 2 3)'))

# Get stats after evaluation
stats = evaluator.get_stats()
print(f"Steps: {stats.get_step_count()}")      # Number of evaluation steps
print(f"Start: {stats.get_start_time()}")       # Unix timestamp when started
print(f"End: {stats.get_end_time()}")           # Unix timestamp when completed
print(f"Elapsed: {stats.get_elapsed_time()}s")  # Total time in seconds
print(f"Complete: {stats.is_complete()}")       # True if evaluation finished
```

### EvaluationStats Methods

| Method | Description |
|--------|-------------|
| `get_step_count()` | Number of evaluation steps executed (thread-safe) |
| `get_start_time()` | Unix timestamp when evaluation started (thread-safe) |
| `get_end_time()` | Unix timestamp when evaluation completed (raises `EvaluationNotComplete` if not done) |
| `get_elapsed_time()` | Elapsed time in seconds (works during and after evaluation) |
| `is_complete()` | Whether evaluation has completed |

### Monitoring During Evaluation

Stats can be safely accessed from another thread while evaluation is running:

```python
import threading
import time
from txwtf.cfos.script import CFOSScriptEvaluator

evaluator = CFOSScriptEvaluator()

def monitor():
    while True:
        stats = evaluator.get_stats()
        if stats and stats.get_start_time():
            print(f"Steps so far: {stats.get_step_count()}")
            print(f"Elapsed: {stats.get_elapsed_time():.3f}s")
            if stats.is_complete():
                break
        time.sleep(0.1)

# Start monitoring in background
monitor_thread = threading.Thread(target=monitor, daemon=True)
monitor_thread.start()

# Run a long evaluation
script = '(begin (set n 0) (while (< n 10000) (set n (+ n 1))) n)'
result = evaluator.evaluate(evaluator.parse(script))
```

### Async Evaluator Statistics

```python
import asyncio
from txwtf.cfos.script import AsyncCFOSScriptEvaluator

async def main():
    evaluator = AsyncCFOSScriptEvaluator()
    
    async def monitor():
        while True:
            stats = evaluator.get_stats()
            if stats and stats.is_complete():
                print(f"Final steps: {stats.get_step_count()}")
                break
            await asyncio.sleep(0.01)
    
    await asyncio.gather(
        evaluator.evaluate_script('(begin (set x 0) (while (< x 100) (set x (+ x 1))) x)'),
        monitor()
    )

asyncio.run(main())
```

### Stackless Evaluator Statistics

For stackless evaluators, stats are stored in the `EvaluatorState` and are serialized with the state:

```python
from txwtf.cfos.script import StacklessCFOSScriptEvaluator, EvaluatorState

evaluator = StacklessCFOSScriptEvaluator()
state = evaluator.create_state('(+ 1 2 3)')
evaluator.run(state)

# Access stats from state
stats = state.get_stats()
print(f"Steps: {stats.get_step_count()}")

# Or via evaluator (returns stats from current/most recent state)
stats = evaluator.get_stats()

# Stats are preserved across serialization
json_state = state.to_json()
restored = EvaluatorState.from_json(json_state)
print(f"Restored steps: {restored.stats.get_step_count()}")
```

### Exception Types

| Exception | Cause |
|-----------|-------|
| `EvaluationTimeout` | Evaluation exceeded the specified timeout |
| `EvaluationInterrupted` | `interrupt()` was called during evaluation |
| `EvaluationNotComplete` | `get_end_time()` called before evaluation completed |

## Error Handling

| Error | Cause |
|-------|-------|
| `ValueError: Parsing error` | Invalid S-expression syntax |
| `ValueError: Invalid expression head` | Unknown function/symbol at head of list |
| `NameError: Undefined variable` | Symbol not found in any scope |
| `TypeError: Arg mismatch` | Wrong number of arguments to function |
| `EvaluationTimeout` | Script exceeded the specified timeout |
| `EvaluationInterrupted` | Script was interrupted via `interrupt()` |
| `EvaluationNotComplete` | Accessing end_time before evaluation completed |

## Complete Example

```python
from txwtf.cfos.script import CFOSScriptEvaluator

evaluator = CFOSScriptEvaluator()

# Define a banking workflow
script = '''
(begin
  (defclass Account
    (init (self owner initial)
      (set-attr self "owner" owner)
      (set-attr self "balance" initial))
    (deposit (self amount)
      (set-attr self "balance" (+ (get-attr self "balance") amount)))
    (withdraw (self amount)
      (if (< (get-attr self "balance") amount)
        (return "Insufficient funds"))
      (set-attr self "balance" (- (get-attr self "balance") amount)))
    (get-balance (self)
      (get-attr self "balance")))
  
  (set acct (Account "Alice" 1000))
  (send acct "deposit" 500)
  (send acct "withdraw" 200)
  (send acct "get-balance"))
'''

expr = evaluator.parse(script)
result = evaluator.evaluate(expr)
print(result)  # 1300
```

## Stackless Evaluators

The stackless evaluators (`StacklessCFOSScriptEvaluator` and `AsyncStacklessCFOSScriptEvaluator`) provide an alternative evaluation strategy that uses an explicit evaluation stack instead of Python's call stack. This enables:

- **Pause/Resume across processes**: Serialize evaluation state, save it, and resume later
- **Cross-machine migration**: Move running scripts between machines
- **Fine-grained control**: Execute step-by-step for debugging or scheduling
- **Cooperative multitasking**: Run multiple scripts with controlled time slicing

### Basic Usage

```python
from txwtf.cfos.script import StacklessCFOSScriptEvaluator, EvaluatorState

# Create evaluator
evaluator = StacklessCFOSScriptEvaluator()

# Create evaluation state from script
state = evaluator.create_state('(+ 1 2 3)')

# Run to completion
result = evaluator.run(state)  # Returns 6

# Or step-by-step execution
state = evaluator.create_state('(+ 1 2 3)')
while not state.done:
    evaluator.step(state)
print(state.result)  # 6
```

### State Serialization

The key feature of stackless evaluators is that the evaluation state can be serialized to JSON, stored, transmitted, and resumed on a different machine:

```python
from txwtf.cfos.script import StacklessCFOSScriptEvaluator, EvaluatorState

evaluator = StacklessCFOSScriptEvaluator()

# Start a long-running computation
state = evaluator.create_state('''
    (begin
        (set sum 0)
        (for i (list 1 2 3 4 5 6 7 8 9 10)
            (set sum (+ sum i)))
        sum)
''')

# Run for a few steps
for _ in range(20):
    if evaluator.step(state):
        break

# Serialize to JSON
json_state = state.to_json()

# Save to file, database, or send over network
with open('evaluation_state.json', 'w') as f:
    f.write(json_state)

# ... Later, possibly on a different machine ...

# Load and restore
with open('evaluation_state.json', 'r') as f:
    json_state = f.read()

restored_state = EvaluatorState.from_json(json_state)

# Create a new evaluator and continue
new_evaluator = StacklessCFOSScriptEvaluator()
result = new_evaluator.run(restored_state)
print(result)  # 55
```

### Cooperative Scheduling

The `max_steps` parameter allows cooperative multitasking:

```python
from txwtf.cfos.script import StacklessCFOSScriptEvaluator

evaluator = StacklessCFOSScriptEvaluator()

# Create multiple evaluation states
states = [
    evaluator.create_state(f'(+ {i} {i})') 
    for i in range(10)
]

# Round-robin scheduling with 10 steps per task
while any(not s.done for s in states):
    for state in states:
        if not state.done:
            evaluator.run(state, max_steps=10)

# Collect results
results = [s.result for s in states]
```

### Async Stackless Evaluator

For async I/O operations and concurrent evaluation:

```python
import asyncio
from txwtf.cfos.script import AsyncStacklessCFOSScriptEvaluator, EvaluatorState

async def main():
    # Define async callbacks for I/O
    async def async_fetch(url):
        await asyncio.sleep(0.1)  # Simulate network delay
        return f"data from {url}"
    
    evaluator = AsyncStacklessCFOSScriptEvaluator(
        async_callbacks={'fetch': async_fetch}
    )
    
    # Create and run state
    state = evaluator.create_state('(fetch "https://api.example.com")')
    result = await evaluator.run(state)
    
    # Serialize and resume (same as sync version)
    json_state = state.to_json()
    restored = EvaluatorState.from_json(json_state)
    
    # Can also run concurrently
    states = [
        evaluator.create_state(f'(+ 1 {i})') 
        for i in range(5)
    ]
    
    async def run_state(s):
        return await evaluator.run(s)
    
    results = await asyncio.gather(*[run_state(s) for s in states])

asyncio.run(main())
```

### State Classes

| Class | Description |
|-------|-------------|
| `EvaluatorState` | Complete evaluation state (stack, result, environments) |
| `EvalFrame` | Single frame on the evaluation stack |
| `Closure` | Serializable representation of a lambda/function |

### EvaluatorState Methods

| Method | Description |
|--------|-------------|
| `to_json()` | Serialize state to JSON string |
| `to_dict()` | Serialize state to dictionary |
| `from_json(json_str)` | Restore state from JSON string |
| `from_dict(data)` | Restore state from dictionary |
| `get_stats()` | Get evaluation statistics (EvaluationStats object) |
| `is_done()` | Thread-safe check if evaluation is complete |
| `get_result()` | Thread-safe access to evaluation result |

### Evaluator Methods

| Method | Description |
|--------|-------------|
| `create_state(script, env)` | Create new evaluation state |
| `step(state)` | Execute single evaluation step |
| `run(state, max_steps, timeout)` | Run until done or limits |
| `evaluate(expr, env, timeout)` | Convenience method (like recursive) |
| `evaluate_script(script, env, timeout)` | Parse and evaluate |
| `pause()` | Pause evaluation |
| `resume()` | Resume paused evaluation |
| `interrupt()` | Interrupt evaluation |
| `get_stats()` | Get stats from current/most recent state |

### Serialization Considerations

The following are fully serializable:
- Primitive values (numbers, strings, booleans, None)
- Lists and dictionaries (with sharing preserved)
- Symbols
- Closures (with captured environment)
- DSL class instances
- Environment chains and variable bindings

The following cannot be serialized:
- Python functions/lambdas (replaced with placeholder)
- Python objects (replaced with placeholder)
- File handles, network connections, etc.

When deserializing, lost non-serializable values are replaced with `None`. Ensure your scripts don't depend on Python objects if you need cross-machine migration.

### Mutable Object Sharing

The serialization system preserves sharing relationships for mutable objects. If two variables reference the same list or dictionary, that relationship is maintained after deserialization:

```python
from txwtf.cfos.script import StacklessCFOSScriptEvaluator, EvaluatorState

evaluator = StacklessCFOSScriptEvaluator()

# Script where 'items' is mutated after being assigned
state = evaluator.create_state('''
    (begin
        (set items (list 1 2 3))
        (append items 4)
        (append items 5)
        items)
''')

# Run partway through (before appends complete)
for _ in range(15):
    if evaluator.step(state):
        break

# Serialize and restore
json_state = state.to_json()
restored_state = EvaluatorState.from_json(json_state)

# Continue execution - appends work correctly because
# list sharing is preserved across serialization
new_evaluator = StacklessCFOSScriptEvaluator()
result = new_evaluator.run(restored_state)
print(result)  # [1, 2, 3, 4, 5]
```

This is achieved through an object registry that assigns unique IDs to mutable objects during serialization. References to the same object serialize as `{"__list_ref__": id}` or `{"__dict_ref__": id}`, which are resolved back to the original shared object during deserialization.

### Example: Job Queue System

```python
import json
from txwtf.cfos.script import StacklessCFOSScriptEvaluator, EvaluatorState

class JobQueue:
    def __init__(self):
        self.evaluator = StacklessCFOSScriptEvaluator()
        self.pending_jobs = []  # List of (job_id, state_json)
    
    def submit(self, job_id: str, script: str):
        """Submit a new job."""
        state = self.evaluator.create_state(script)
        state_json = state.to_json()
        self.pending_jobs.append((job_id, state_json))
    
    def process_batch(self, max_steps_per_job: int = 100):
        """Process pending jobs with fair scheduling."""
        still_pending = []
        results = {}
        
        for job_id, state_json in self.pending_jobs:
            state = EvaluatorState.from_json(state_json)
            self.evaluator.run(state, max_steps=max_steps_per_job)
            
            if state.done:
                results[job_id] = state.result
            else:
                # Re-serialize and keep for next batch
                still_pending.append((job_id, state.to_json()))
        
        self.pending_jobs = still_pending
        return results

# Usage
queue = JobQueue()
queue.submit("job1", "(begin (set x 0) (while (< x 100) (set x (+ x 1))) x)")
queue.submit("job2", "(+ 1 2 3)")
queue.submit("job3", "(* 4 5 6)")

# Process until all done
all_results = {}
while queue.pending_jobs:
    batch_results = queue.process_batch(max_steps_per_job=50)
    all_results.update(batch_results)

print(all_results)  # {'job2': 6, 'job3': 120, 'job1': 100}
```

## CFOS Scheduler

The CFOS Scheduler provides an operating system-like process scheduler for running multiple CFOS scripts concurrently. It wraps the stackless evaluators and provides process management, scheduling policies, signal handling, and concurrent execution.

### Basic Usage

```python
from txwtf.cfos.scheduler import CFOSScheduler, SchedulingPolicy
from txwtf.cfos.script import StacklessCFOSScriptEvaluator

# Create evaluator and scheduler
evaluator = StacklessCFOSScriptEvaluator()
scheduler = CFOSScheduler(evaluator)

# Submit scripts as processes
pid1 = scheduler.execute('(+ 1 2 3)', name='addition')
pid2 = scheduler.execute('(* 4 5)', name='multiply')

# Run until all complete
results = scheduler.run()
print(results)  # {1: 6, 2: 20}
```

### Async Scheduler

```python
import asyncio
from txwtf.cfos.scheduler import AsyncCFOSScheduler
from txwtf.cfos.script import AsyncStacklessCFOSScriptEvaluator

async def main():
    evaluator = AsyncStacklessCFOSScriptEvaluator()
    scheduler = AsyncCFOSScheduler(evaluator)
    
    pid1 = scheduler.execute('(+ 1 2)')
    pid2 = scheduler.execute('(* 3 4)')
    
    results = await scheduler.run()
    print(results)  # {1: 3, 2: 12}

asyncio.run(main())
```

### Scheduling Policies

The scheduler supports three scheduling policies:

| Policy | Description |
|--------|-------------|
| `ROUND_ROBIN` | Equal time slices for all processes (default) |
| `PRIORITY` | Strict priority-based (lower nice value = higher priority) |
| `PRIORITY_RR` | Priority-based with round-robin among same priority |

```python
from txwtf.cfos.scheduler import CFOSScheduler, SchedulingPolicy

# Priority-based scheduling
scheduler = CFOSScheduler(evaluator, policy=SchedulingPolicy.PRIORITY)

# Or using string
scheduler = CFOSScheduler(evaluator, policy='priority')

# Submit with priority (Unix nice-style: -20 to 19, lower = higher priority)
pid_high = scheduler.execute('(+ 1 2)', priority=-10)  # High priority
pid_normal = scheduler.execute('(+ 3 4)', priority=0)   # Normal priority
pid_low = scheduler.execute('(+ 5 6)', priority=10)     # Low priority
```

### Concurrent Execution

The scheduler supports parallel execution of multiple processes using threads (sync) or coroutines (async):

```python
# Sync scheduler - uses ThreadPoolExecutor
scheduler = CFOSScheduler(evaluator)
for i in range(10):
    scheduler.execute(f'(+ {i} 1)')

# Step 4 processes in parallel
stepped = scheduler.step(concurrency=4)
print(f"Stepped {stepped} processes")

# Run with concurrency
results = scheduler.run(concurrency=4)
```

```python
# Async scheduler - uses asyncio.gather
scheduler = AsyncCFOSScheduler(evaluator)
for i in range(10):
    scheduler.execute(f'(+ {i} 1)')

# Step processes in parallel
stepped = await scheduler.step(concurrency=4)

# Run with concurrency
results = await scheduler.run(concurrency=4)
```

### Process Control

```python
# Pause a process
scheduler.pause(pid)
print(scheduler.get_process(pid).status)  # ProcessStatus.PAUSED

# Resume a paused process
scheduler.resume(pid)

# Kill a process
scheduler.kill(pid)

# Change priority
scheduler.set_priority(pid, -5)  # Increase priority
```

### Process Information

```python
# List all processes
for proc_info in scheduler.list_processes():
    print(f"PID {proc_info['pid']}: {proc_info['name']} - {proc_info['status']}")

# Get detailed process info
info = scheduler.get_process_info(pid)
print(f"Steps: {info['step_count']}")
print(f"Stack depth: {info['stack_depth']}")
print(f"Current phase: {info['current_phase']}")
print(f"Global env: {info['global_env']}")
print(f"Local env: {info['local_env']}")

# Get process object
process = scheduler.get_process(pid)
print(f"Priority: {process.priority}")
print(f"Stats: {process.get_stats().get_elapsed_time()}s")

# Get result after termination
result = scheduler.get_result(pid)

# Get all results
results = scheduler.get_results()
```

### Signal Handling

Processes can define signal handlers that run when a signal is received:

```python
# Define signal handlers when submitting
pid = scheduler.execute(
    '(begin (set x 0) (while t (set x (+ x 1))))',  # Infinite loop
    signal_handlers={
        'SIGUSR1': '(set x (* x 2))',  # Double x on SIGUSR1
        'SIGTERM': '(return x)',        # Return current x on SIGTERM
    }
)

# Start scheduler in background
import threading
thread = threading.Thread(target=scheduler.run, daemon=True)
thread.start()

# Send signals from another thread
time.sleep(0.1)
scheduler.send_signal(pid, 'SIGUSR1')  # Signal handler runs
time.sleep(0.1)
scheduler.send_signal(pid, 'SIGKILL')  # SIGKILL cannot be caught - kills immediately
```

**Note:** `SIGKILL` cannot be caught and immediately terminates the process.

### Scheduler Loop Options

```python
# Run with delay between steps
results = scheduler.run(delay=0.01)  # 10ms delay

# Run with step limit
results = scheduler.run(max_steps=1000)

# Run with time limit
results = scheduler.run(max_time=5.0)  # 5 second limit

# Combine options
results = scheduler.run(
    delay=0.001,
    max_steps=10000,
    max_time=60.0,
    concurrency=4
)

# Stop scheduler from another thread
def stop_later():
    time.sleep(1.0)
    scheduler.stop()

threading.Thread(target=stop_later).start()
scheduler.run()
```

### Blocking Step

The `step()` method supports a `block` parameter that causes it to wait until
a process is available to execute, rather than returning immediately with 0.
This is useful for implementing an efficient event loop that idles without
consuming CPU when no work is available.

```python
import threading

scheduler = CFOSScheduler(evaluator)

# Worker thread that blocks until work is available
def worker():
    while True:
        # Blocks until a process is available or stop() is called
        stepped = scheduler.step(block=True)
        if stepped == 0:
            # stop() was called
            break
        print(f"Stepped {stepped} process(es)")

# Start worker thread
worker_thread = threading.Thread(target=worker, daemon=True)
worker_thread.start()

# Submit processes at any time - worker will wake up
time.sleep(0.5)
scheduler.execute('(+ 1 2)')  # Wakes up the worker

time.sleep(0.5)
scheduler.execute('(* 3 4)')  # Wakes up the worker again

# Stop the worker
scheduler.stop()  # Wakes worker, returns 0 from step()
worker_thread.join()
```

**With concurrency:**

```python
# Block until processes available, then step up to 4 in parallel
stepped = scheduler.step(concurrency=4, block=True)
```

**Async version:**

```python
async def async_worker():
    while True:
        stepped = await scheduler.step(block=True)
        if stepped == 0:
            break
        print(f"Stepped {stepped} process(es)")

# Run worker as a task
worker_task = asyncio.create_task(async_worker())

# Submit processes
await asyncio.sleep(0.1)
scheduler.execute('(+ 10 20)')  # Wakes up the worker

# Stop worker
scheduler.stop()
await worker_task
```

**Behavior:**
- `block=False` (default): Returns immediately with 0 if no processes available
- `block=True`: Waits until a process becomes available or `stop()` is called
- Wakes up when: `execute()` adds a new process, `resume()` unpauses a process
- Returns 0 when `stop()` is called while blocking
```

### Scheduler Serialization

One of the most powerful features of the CFOS architecture is full state serialization. The scheduler can be paused, serialized to JSON, transmitted to another machine, and resumed with all processes continuing exactly where they left off.

**Sync Scheduler:**

```python
from txwtf.cfos.scheduler import CFOSScheduler
from txwtf.cfos.script import StacklessCFOSScriptEvaluator

# Machine 1: Start execution
evaluator = StacklessCFOSScriptEvaluator()
scheduler = CFOSScheduler(evaluator)

pid = scheduler.execute('''
    (begin
        (set counter 0)
        (set sum 0)
        (while (< counter 100)
            (begin
                (set sum (+ sum counter))
                (set counter (+ counter 1))))
        sum)
''')

# Run partially
for _ in range(50):
    scheduler.step()

# Serialize complete state to JSON (can store or transmit)
wire_data = scheduler.to_json()

# --- Transmit wire_data to another machine ---

# Machine 2: Resume execution
new_evaluator = StacklessCFOSScriptEvaluator()
new_scheduler = CFOSScheduler.from_json(wire_data, evaluator=new_evaluator)

# Continue execution to completion
results = new_scheduler.run()
print(results[pid])  # 4950 (sum of 0..99)
```

**Async Scheduler:**

```python
import asyncio
from txwtf.cfos.scheduler import AsyncCFOSScheduler
from txwtf.cfos.script import AsyncStacklessCFOSScriptEvaluator

async def machine1():
    evaluator = AsyncStacklessCFOSScriptEvaluator()
    scheduler = AsyncCFOSScheduler(evaluator)
    
    pid = scheduler.execute('(begin (set x 0) (while (< x 50) (set x (+ x 1))) x)')
    
    # Run partially with concurrency
    for _ in range(10):
        await scheduler.step(concurrency=2)
    
    return scheduler.to_json()

async def machine2(wire_data):
    evaluator = AsyncStacklessCFOSScriptEvaluator()
    scheduler = AsyncCFOSScheduler.from_json(wire_data, evaluator=evaluator)
    
    return await scheduler.run(concurrency=4)

# Simulate cross-machine execution
wire_data = asyncio.run(machine1())
results = asyncio.run(machine2(wire_data))
```

**Serialization Methods:**

| Method | Description |
|--------|-------------|
| `to_dict()` | Serialize scheduler state to a dictionary |
| `to_json()` | Serialize scheduler state to a JSON string |
| `load_state(data)` | Load state into existing scheduler (replaces current state) |
| `load_json(json_str)` | Load state from JSON string |
| `from_dict(data, evaluator)` | Create new scheduler from serialized state (class method) |
| `from_json(json_str, evaluator)` | Create new scheduler from JSON (class method) |

**Process Serialization:**

Individual processes can also be serialized:

```python
from txwtf.cfos.scheduler import CFOSProcess

# Get a process
process = scheduler.get_process(pid)

# Serialize process state
serialized = process.serialize()

# Later, recreate the process
restored = CFOSProcess.deserialize(serialized)
```

**What Gets Serialized:**
- Complete evaluator state (call stack, environments, expression tree)
- All processes with their status (ready, paused, running, etc.)
- Process priorities and signal handlers
- Scheduler metadata (policy, next PID, counters)
- Schema version for future compatibility

**Use Cases:**
- **Distributed computing**: Migrate workloads between nodes
- **Checkpointing**: Save progress and resume after failures
- **Debugging**: Capture exact state at a point in time
- **Scaling**: Serialize busy processes and resume on less loaded servers
- **Persistence**: Store running scripts to disk for later resumption

### Running in Background

```python
import threading

# Run scheduler in background thread
scheduler = CFOSScheduler(evaluator)
scheduler.execute('(+ 1 2)')

thread = threading.Thread(target=scheduler.run, daemon=True)
thread.start()

# Submit more processes while running
scheduler.execute('(* 3 4)')

# Check status
print(f"Running: {scheduler.is_running()}")
print(f"Runnable: {scheduler.get_runnable_count()}")

# Stop and wait
scheduler.stop()
thread.join()
```

### Completion Callbacks

```python
def on_done(result):
    print(f"Process completed with result: {result}")

pid = scheduler.execute('(+ 100 200)', on_complete=on_done)
scheduler.run()
# Prints: Process completed with result: 300

# Async callback
async def async_on_done(result):
    await save_to_database(result)

pid = async_scheduler.execute('(+ 1 2)', on_complete=async_on_done)
await async_scheduler.run()
```

### Scheduler Statistics

```python
stats = scheduler.get_scheduler_stats()
print(f"Total steps: {stats['total_steps']}")
print(f"Total processes: {stats['total_processes']}")
print(f"Running processes: {stats['running_processes']}")
print(f"Terminated processes: {stats['terminated_processes']}")
print(f"Paused processes: {stats['paused_processes']}")
print(f"Policy: {stats['policy']}")
```

### Cleanup

```python
# Remove terminated processes to free memory
removed = scheduler.remove_terminated()
print(f"Removed {len(removed)} processes")

# Clear all processes
scheduler.clear()
```

### Scheduler API Reference

#### CFOSScheduler / AsyncCFOSScheduler

| Method | Description |
|--------|-------------|
| `execute(script, name, priority, uid, gid, max_steps, timeout, env, signal_handlers, on_complete)` | Submit a script, returns PID |
| `step(concurrency=1, block=False)` | Execute steps on scheduled processes; if `block=True`, waits until processes available |
| `run(delay, max_steps, max_time, concurrency)` | Run scheduler loop |
| `stop()` | Request scheduler to stop |
| `is_running()` | Check if scheduler is running |
| `pause(pid)` | Pause a process |
| `resume(pid)` | Resume a paused process |
| `kill(pid)` | Kill a process |
| `set_priority(pid, priority)` | Set process priority |
| `set_max_steps(pid, max_steps)` | Set maximum steps allowed for a process (None = unlimited) |
| `set_timeout(pid, timeout)` | Set maximum elapsed time in seconds for a process (None = unlimited) |
| `send_signal(pid, signal)` | Send signal to process |
| `list_processes()` | List all processes |
| `get_process(pid)` | Get process object by PID |
| `get_process_info(pid)` | Get detailed process info |
| `get_process_state(pid)` | Get serialized process state |
| `get_result(pid)` | Get result of terminated process |
| `get_results()` | Get all terminated results |
| `has_running_processes()` | Check for non-terminated processes |
| `get_runnable_count()` | Count runnable processes |
| `get_scheduler_stats()` | Get scheduler statistics |
| `remove_terminated()` | Remove terminated processes |
| `clear()` | Remove all processes |
| `to_dict()` | Serialize complete scheduler state to dictionary |
| `to_json()` | Serialize complete scheduler state to JSON string |
| `load_state(data)` | Load serialized state into scheduler |
| `load_json(json_str)` | Load serialized state from JSON string |
| `from_dict(data, evaluator)` | Create scheduler from serialized state (classmethod) |
| `from_json(json_str, evaluator)` | Create scheduler from JSON string (classmethod) |

#### CFOSProcess

| Property/Method | Description |
|-----------------|-------------|
| `pid` | Process ID |
| `name` | Process name |
| `state` | EvaluatorState object |
| `status` | ProcessStatus enum |
| `priority` | Nice value (-20 to 19) |
| `uid` | User ID (0 = root/system) |
| `gid` | Group ID (0 = root/system) |
| `max_steps` | Maximum steps allowed (None = unlimited) |
| `timeout` | Maximum elapsed time in seconds (None = unlimited) |
| `create_time` | Creation timestamp |
| `exit_code` | Result when terminated |
| `exit_error` | Exception if terminated with error |
| `get_stats()` | Get EvaluationStats |
| `get_step_count()` | Current step count |
| `get_global_env()` | Global environment dict |
| `get_local_env()` | Current local environment |
| `get_stack_depth()` | Stack depth |
| `get_current_expr()` | Current expression |
| `get_current_phase()` | Current evaluation phase |
| `to_dict()` | Serialize to dictionary (summary info) |
| `serialize()` | Serialize complete process state for restoration |
| `deserialize(data)` | Recreate process from serialized state (classmethod) |

#### ProcessStatus

| Status | Description |
|--------|-------------|
| `READY` | Ready to run |
| `RUNNING` | Currently being stepped |
| `PAUSED` | Paused by user |
| `WAITING` | Waiting for signal or I/O |
| `TERMINATED` | Finished execution |
| `KILLED` | Killed by user |

### Example: Multi-tenant Script Executor

```python
from txwtf.cfos.scheduler import CFOSScheduler, SchedulingPolicy
from txwtf.cfos.script import StacklessCFOSScriptEvaluator
import threading

class ScriptExecutor:
    """Multi-tenant script executor with fair scheduling."""
    
    def __init__(self):
        self.evaluator = StacklessCFOSScriptEvaluator()
        self.scheduler = CFOSScheduler(
            self.evaluator, 
            policy=SchedulingPolicy.PRIORITY_RR
        )
        self._thread = None
    
    def start(self):
        """Start the executor in background."""
        self._thread = threading.Thread(
            target=self.scheduler.run,
            kwargs={'concurrency': 4, 'delay': 0.001},
            daemon=True
        )
        self._thread.start()
    
    def submit(self, user_id: str, script: str, priority: int = 0) -> int:
        """Submit a script for a user."""
        return self.scheduler.execute(
            script,
            name=f"user-{user_id}",
            priority=priority,
            env={'user_id': user_id},
        )
    
    def get_status(self, pid: int) -> dict:
        """Get script execution status."""
        info = self.scheduler.get_process_info(pid)
        if info:
            return {
                'status': info['status'],
                'steps': info['step_count'],
                'elapsed': info['elapsed_time'],
                'result': info['result'] if info['done'] else None,
            }
        return None
    
    def cancel(self, pid: int) -> bool:
        """Cancel a running script."""
        return self.scheduler.kill(pid)
    
    def stop(self):
        """Stop the executor."""
        self.scheduler.stop()
        if self._thread:
            self._thread.join(timeout=5.0)

# Usage
executor = ScriptExecutor()
executor.start()

# Users submit scripts
pid1 = executor.submit('alice', '(+ 1 2 3)')
pid2 = executor.submit('bob', '(* 4 5 6)', priority=-5)  # Higher priority

# Check status
import time
time.sleep(0.1)
print(executor.get_status(pid1))
print(executor.get_status(pid2))

executor.stop()
```

