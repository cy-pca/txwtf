# The DSL: state_exec

TX.WTF's S-expression DSL used to be its own module, `txwtf.cfos`. It is now
libcvc's **state_exec**, the C++ port of that module, loaded through pycvc
([LIBCVC_INTEGRATION.md](roadmap/LIBCVC_INTEGRATION.md), LC1). `txwtf.cfos` is gone.

The language is documented in transfix/libcvc:

- [STATE_EXEC_GRAMMAR.md](https://github.com/transfix/libcvc/blob/master/docs/STATE_EXEC_GRAMMAR.md):
  the syntax and the parser's settings;
- [STATE_EXEC_DEVELOPER_GUIDE.md](https://github.com/transfix/libcvc/blob/master/docs/STATE_EXEC_DEVELOPER_GUIDE.md):
  special forms, built-ins, classes, the state tree and processes;
- [STATE_EXEC_EXCEPTIONS.md](https://github.com/transfix/libcvc/blob/master/docs/STATE_EXEC_EXCEPTIONS.md):
  `try`, `catch` and the exception classes;
- pycvc's [README](https://github.com/transfix/libcvc/blob/master/bindings/pycvc/README.md),
  "state_exec DSL", and
  [PYCVC_STATE_EXEC_PARITY.md](https://github.com/transfix/libcvc/blob/master/docs/PYCVC_STATE_EXEC_PARITY.md):
  the Python side.

## Running a program

```python
from txwtf.cvc import DslPolicy, run_dsl
from txwtf.dsl import CoreBackend, run

await run_dsl("(+ 1 2)")                              # "3"
await run('(bank-balance 7 "USD")', CoreBackend(engine, user_id))
```

- **`txwtf.cvc.run_dsl(src, policy, natives, output)`** runs a program and
  returns its result as the DSL prints it: a string as itself, nil as `""`, a list
  as `(1 2 3)`.
  - Each run gets a fresh state_exec `Exec` over a fresh, private pycvc app tree,
    with no access to server state. Nothing carries over from one run to the next.
  - It runs on one of `MAX_CONCURRENT_RUNS` (4) threads of its own, so the event
    loop (and, hosted, the relay) never waits on it. More runs wait their turn.
  - `(print ...)` appends a line to `output`, if it's given.
- **`txwtf.dsl.run(src, backend)`** is `run_dsl` with TX.WTF's verbs, below.

### Limits

`DslPolicy` sets them. Passing one ends the program, and `run_dsl` raises
`DslLimitError` naming it: `max_steps_exceeded`, `time_limit_exceeded`,
`memory_limit_exceeded`, `wall_time_exceeded` or `output_limit_exceeded`. A
program can't catch its way past one.

| Field | Default | Meaning |
|---|---|---|
| `max_steps` | 10,000,000 | evaluator steps (about 2 million a second) |
| `max_time` | 10 s | evaluation time, not counting waits on verbs or `sleep` |
| `max_memory` | 64 MiB | the program's heap: its lists, dicts and strings |
| `max_wall_time` | 60 s | start to finish, waits included; every verb call and `sleep` checks it |
| `idle_timeout` | 30 s | waiting with nothing pending |
| `native_timeout` | 30 s | one verb call |
| `native_concurrency` | 4 | verb calls running at once (`-async` forms can start many) |
| `max_output` | 64 KiB | what `print` writes |
| `max_source` | 64 KiB | the program's text |

Other errors raise `DslError`: a syntax error, or a DSL error the program didn't
catch. A run can't be cancelled from outside once it starts (pycvc's `Exec` has no
cancel yet), so every wait it can make is bounded instead.

### What a program can't do

A program is one state_exec process, and the limits hold because nothing leaves
it. Every state_exec intrinsic except those in `txwtf.cvc.RUN_INTRINSICS` is
refused with a `PermissionError` (deny by default, so one a later libcvc adds is
refused too):

- starting, forking, signalling or listing processes (`spawn`, `spawn-isolated`,
  `fork`, `kill`, `ps`, ...);
- messages and locks (`msg-send`, `msg-recv`, `with-lock`, ...);
- writing or watching its tree (`state-set`, `state-delete`, `state-watch`, ...).

It keeps the language and its library, `await` and `await-all` for its verbs'
futures, its own accounting (`step-count`, `memory-usage`, `time-elapsed`, ...),
and reads of its private tree. `sleep` is `run_dsl`'s own, bounded by
`max_wall_time`.

## TX.WTF's verbs

Each verb does what the API does, as the caller. `CoreBackend(engine, user_id)`
calls the same core functions as the API's routes, in that user's session, so the
same permission checks apply. `ClientBackend(client)` calls the API through
txwtf-client, as its logged-in user.

`CoreBackend` trusts its `user_id`. The caller must have authenticated that user,
as the API's `JWTBearer` does before a route opens its session. It refuses the
system user, whose sessions skip the permission checks.

| Verb | Returns | API |
|---|---|---|
| `(bank-accounts)` | the caller's account ids | `GET /bank/accounts` |
| `(bank-currencies)` | currency symbols | `GET /bank/currencies` |
| `(bank-balance account currency)` | a decimal string | `GET /bank/balance` |
| `(bank-transfer from to amount currency)` | nil | `POST /bank/transfer` |
| `(bank-ledger account [currency])` | ledger entries (dicts) | `GET /bank/ledger` |
| `(market-last-price symbol1 symbol2)` | a decimal string, or nil | `GET /market/last_price` |
| `(market-orders account [currency])` | orders (dicts) | `GET /market/orders` |
| `(market-limit-order account currency exchange-currency amount exchange-amount)` | the order | `POST /market/limit_order` |
| `(market-cancel-order order-id)` | nil | `POST /market/limit_order/cancel` |

- **Each verb has an `-async` form** too, `(bank-balance-async account currency)`,
  which returns a future for `await` or `await-all`. That makes 18 callable names.
  At most `native_concurrency` calls run at once.
- **Amounts and prices** are decimal strings, since state_exec has no decimal type
  and a float would round them. An amount argument may be a string, an int or a
  float, and must be positive.
- **Refusals**, such as an account that isn't yours or a balance that's too small,
  raise a `PythonError` the program can catch:

  ```lisp
  (try (bank-transfer 7 9 "12.50" "USD")
    (catch (PythonError e) (str-concat "refused: " (get-attr e "message"))))
  ```

## Coming from cfos

Every cfos test program that evaluated to data runs unchanged on state_exec and
gives cfos's result: 448 programs, in `tests/test_state_exec_programs.py`. What
changed:

- **`super` names the method with a symbol:** `(super self add x)`, not
  `(super self "add" x)`. `send` still takes a string.
- **A macro call evaluates its expansion** where the macro is called, as in other
  Lisps. In cfos it returned the code, to `eval` later. To keep code for later,
  quote it.
- **`(root)` sees the limits first.** `run_dsl` puts its limits on a program with
  a call before the program's own forms, so `(root)` is
  `(begin (__txwtf_limits__) <the program's forms>...)`, and the first form is
  `(nth (root) 2)`. This goes once pycvc's `Exec` takes limits itself.
- **No Python objects cross:** `run_dsl` returns the printed result. Passing
  Python functions, classes or instances in, and `wrap_to_py`, are gone; natives
  (`run_dsl`'s `natives`, pycvc's `register_fn` and `register_async_coro`) take
  their place.
- **The evaluator and scheduler classes** (`CFOSScriptEvaluator`,
  `CFOSScheduler`, serialization, pause and resume) are pycvc's now, under the C++
  names: `pycvc.Exec`, `pycvc.ExecPool`, `pycvc.async_scheduler`,
  `pycvc.stackless_evaluator`.
