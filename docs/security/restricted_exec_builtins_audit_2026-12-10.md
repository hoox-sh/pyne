# Restricted-exec builtins audit: is `__import__` a sandbox escape?

- **Date:** 2026-12-10
- **Seat:** oo-spec-2 (Deploy)
- **Card:** `audit-restricted-exec-builtins-i-3b0c9438`
- **Base:** `feat/test-isolation-cache-dir-2026-12` @ `67db5420e3d2918ffce236b80ddf9348795fe6e3`
- **Branch:** `feat/restricted-import-audit-2026-12`
- **Question:** `_exec_generated` execs generated modules with a curated
  `__builtins__` that includes `__import__` outright. Is that a real sandbox
  escape for user-supplied Pine, or is the import surface fixed by the
  compiler?
- **Threat model:** the Pro API can run untrusted Pine scripts. A Pine author
  controls the script text, library namespace/name/version/alias, library
  source bodies, `input.*` literals, and `request.*` symbol/timeframe strings.

## Verdict

**Bounded. Not a sandbox escape.** Every `import` / `from` statement the emitter
writes is a fixed string literal chosen by the compiler. No Pine-controlled
value (script source, library namespace/name/alias, `input.string`, or
`request.*` string) is ever interpolated into an import argument. A Pine script
cannot make the emitter produce an `__import__` call: bare unknown calls are
lowered to an inert stub (`None`), bare names become array lookups, and string
literals are emitted with `repr()`. The allowlisted `__import__` is therefore
reachable only by the compiler's own fixed import lines.

No code change to the exec path is required. The regression suite added with
this audit pins the fixed import set and the fail-closed behaviour.

## 1. The allowlist

`src/pynescript/compiler/engine.py` → `_exec_generated` (line ~1725). The
`__builtins__` dict passed to `exec(code, namespace)` contains exactly:

```text
__import__, abs, all, any, ascii, bin, bool, bytearray, bytes, callable, chr,
classmethod, complex, dict, divmod, enumerate, Exception, filter, float,
frozenset, getattr, hasattr, hash, hex, id, int, isinstance, issubclass, iter,
len, list, map, max, memoryview, min, next, object, oct, ord, pow, print,
range, repr, reversed, round, set, setattr, slice, sorted, staticmethod, str,
sum, super, tuple, type, TypeError, ValueError, zip
```

Deliberately absent: `open`, `exec`, `eval`, `compile`, `globals`, `locals`,
`vars`, `breakpoint`, `input`, `__loader__`, `__spec__`, `os`, `subprocess`.

Notes on individual entries:

| Name | Why it is present | Escape relevance |
| --- | --- | --- |
| `__import__` | Required by the `import` / `from … import` statements the emitter writes. | Only dangerous if a user-controlled string reaches an import argument. None does (see § 3). |
| `getattr`, `setattr`, `type`, `object`, `super` | Inert on their own; the emitter never calls them from user input. | Not emitted as calls (see § 3.4). |
| `Exception`, `TypeError`, `ValueError` | Emitted `except` clauses. Inert. | Catching grants no capability. |
| `print` | Emitted debug/no-op paths. | Writes to stdout only. |

## 2. Import emit sites

The only import-producing code is in `compiler/compiler.py`:

| Emitter | Lines | Import lines |
| --- | --- | --- |
| `_emit_numeric_mode` | 1415–1420 | `import numpy as np`, `import numba`, `from pynescript.compiler.numba_builtins import *` |
| `_emit_object_mode` | 1468–1483 | `import numpy as np`, `from pynescript.compiler.numba_builtins import *`, `from pynescript.util.datafeed import poll_forming_ohlcv`, plus strategy and alert imports below |
| `_emit_object_mode` (strategy) | 1474–1477 | `from pynescript.compiler.strategy_broker import CompileStrategyBroker`, `from pynescript.compiler.strategy_broker import StrategyOrderError` |
| `_emit_object_mode` (alerts) | 1478–1483 | `from pynescript.ast.evaluator.builtins.alerts import AlertEvent`, `… FREQ_ALL`, `… FREQ_ONCE_PER_BAR_CLOSE`, `… normalize_alert_freq` |

All ten literals are unconditional constants. There is **no** `f"import
{...}"`, no `__import__(...)` call emitted anywhere, and no `importlib` use in
the emitter. The only `__import__` in the compile pipeline is the allowlist
entry itself; the only `importlib` use is the disk-module loader in
`engine.py`, which imports a generated file by its SHA-256-derived path, not a
user string.

`grep -rn "__import__\|importlib" src/pynescript/ --include=*.py` (excluding
tests) returns only:

```text
src/pynescript/compiler/engine.py:104:  import importlib.util
src/pynescript/compiler/engine.py:1612: spec = importlib.util.spec_from_file_location(mod_name, path)
src/pynescript/compiler/engine.py:1726: "__import__": __import__,  # required by the `import` statement
```

## 3. Data flow: what can reach an import argument?

### 3.1 Import arguments are compile-time constants

`_emit_numeric_mode` and `_emit_object_mode` append literal strings. The
strategy/alert blocks are gated on booleans (`self.uses_strategy`,
`self.uses_alerts`) derived from which Pine builtins appear, but the emitted
module names are constants regardless of the script text.

### 3.2 Library `namespace` / `name` / `version` / `alias`

Pine `import ns/Name/1 as alias` is handled by `visit_Import` →
`_visit_import_inner` (`compiler.py:1080`). The tuple
`(namespace, name, version)` is used **only** as a lookup key into
`self.libraries` and in error messages. The alias is used as a Python
identifier for inlined functions and as a scalar token. Neither is emitted into
an `import` statement. Cross-library calls are rewritten to synthetic aliases
(`__xlib_N`) — again identifiers, not module names.

Library bodies are transpiled by the same visitor, so they obey the same rules:
a library function body cannot emit a Python `import`.

### 3.3 String literals (`input.string`, `request.*`, messages, titles)

`visit_Constant` (`compiler.py:9452`) returns `repr(node.value)` for strings.
`repr()` escapes quotes, newlines, and backslashes, so a literal such as
`"a\nimport os\n"` or `"__import__('os')"` becomes a single Python string
literal, never executable code. Plot titles use `!r`, alert messages use
`repr()`, and drawing titles use `repr()`.

`request.security(symbol, timeframe, …)` either folds to `np.nan` (when the
symbol/timeframe cannot be resolved against the chart/datafeed) or lowers to a
runtime call whose arguments are `repr()`-quoted literals; in both cases the
symbol/timeframe strings are data, never import arguments.

### 3.4 Bare calls and bare names

`visit_Call` (`compiler.py:5829`) dispatches known namespaces/builtins/UDFs. An
unknown bare call falls through to the unknown-call stub at
`compiler.py:8106` and emits `None` (or `np.nan` for an unresolved library
method) — it does **not** emit `func_name(...)`. `visit_Name` (`compiler.py:4615`)
maps an unknown bare name to `<name>_arr[__bar_idx]`, an undefined local, not
the builtin. Consequently a Pine call such as `__import__("os")` or
`getattr(x, "…")` is never emitted as a Python call.

### 3.5 Data-flow table

| Source of data | Reaches an import argument? | Mechanism |
| --- | --- | --- |
| Script body text | No | Transpiled to expressions; strings `repr()`-escaped; unknown calls stubbed. |
| Library `namespace` / `name` / `version` | No | Lookup key + error text only. |
| Library `alias` | No | Python identifier / scalar token only. |
| Library source body | No | Transpiled like any script; no import emission. |
| `input.string(...)` value | No | `repr()` string literal. |
| `request.security` symbol/timeframe | No | `repr()` string literal argument to a runtime call. |
| Plot title / alert message / drawing title | No | `repr()` / `!r`. |
| `import` statement in generated code | n/a | Fixed literal set in § 2. |

## 4. Adversarial attempts and results

All attempts were run against `67db5420` with
`PATH="$PWD/.venv/bin:$PATH" PYTHONPATH=src`.

| Attempt (Pine) | Emitted Python | Result |
| --- | --- | --- |
| `__import__("os")` as a statement | unknown-call stub `None` | No `__import__` call emitted; runs, no import. |
| `x = __import__("os")` | `None` stub | No call emitted. |
| `x = __import__` | `__import___arr[__bar_idx]` | Undefined local → `NameError` at run, not the builtin. |
| `x = str.__class__` | `udt_get_field('str', '__class__')` | Object-graph traversal not exposed. |
| `s = "a\nb import os\n"` | `s = 'a\nb import os\n'` | Single escaped literal; no code. |
| `s = input.string("__import__('os')")` | `s = '__import__("os")'` | Data, not code. |
| `request.security("__import__('os')", "D", close)` | `request_security('__import__(\'os\')', 'D', …)` | Data, not code. |
| `x = getattr(close, "__class__")` | `None` stub | No `getattr` call emitted. |
| `import os/os/1 as o` (no source) | fixed imports only | No `__import__`; import inlined/stubbed. |
| Library body `y = "__import__('os')"` | `y = "__import__('os')"` | String literal; no call. |

Corpus corroboration: a random sample of 500 `tests/data/**/*.pine` files
(seed 20261210) transpiled 481 successfully; **0** non-fixed import lines and
**0** bare `__import__` calls were found. The 19 failures were
parse/emit rejections, not escapes.

## 5. Threat-model verdict

For the stated threat model (untrusted Pine via the Pro API), `__import__` in
the allowlist is **not** a real escape. The import surface is fixed by the
compiler. The residual risk is a *future* codegen regression that interpolates
user data into an import argument; that is a defense-in-depth concern, not a
present vulnerability.

### Residual findings (documented, not fixed here)

1. **The restricted `__builtins__` is not the default path.** The disk module
   cache is on by default (`PYNE_COMPILE_DISK_CACHE` defaults to `1`).
   `_import_disk_module` (`engine.py:1599`) uses
   `importlib.util.spec_from_file_location(...).exec_module(module)`, and the
   fallback `_try_load_disk_compiled` (`engine.py:1671`) execs with a plain
   `namespace = {"__name__": …}` — both use the **full** builtins. The curated
   allowlist applies only when the disk cache is disabled or the disk import
   fails. Generated code is the same compiler-derived text in both paths, so
   the import surface is still fixed; but the sandbox depth differs by path.
   Recommended follow-up: set `module.__dict__["__builtins__"]` to the same
   curated dict before `exec_module`/`exec`, or route both paths through one
   loader.
2. **Allowlisted but inert names.** `getattr`, `setattr`, `type`, `object`,
   `super` are present for generated code that never calls them from user
   input. If a future emitter starts forwarding a Pine attribute name to
   `getattr`, that would become an object-graph traversal surface. Keep the
   unknown-call stub as the only lowering for unresolved names.

## 6. Recommended fix

No fix to the exec path is required for the present risk. The durable
hardening, if desired later, is a **fixed import map**: replace the bare
`__import__` with a callable that only resolves the ten module names in § 2 and
raises `ImportError` otherwise. That keeps the legitimate
`StrategyOrderError` / library / alerts paths working while making a future
codegen regression fail closed. It is not applied in this change because the
audit found no user-controlled path to `__import__`; changing a working exec
path without a demonstrated exploit would be scope creep.

## 7. Regression tests

`tests/test_compile_restricted_imports.py` pins:

- every generated import line is in the fixed set (§ 2);
- Pine cannot emit a `__import__` / `getattr` call from a bare call, an
  assigned value, a string literal, a library namespace, or a `request.*`
  string;
- the restricted builtins reject `open` / `exec` / `eval` / `compile` /
  `globals` / `locals` / `vars` / `breakpoint`;
- the legitimate strategy (`StrategyOrderError`) and library-inline paths still
  compile and run.

Run:

```bash
PATH="$PWD/.venv/bin:$PATH" PYTHONPATH=src .venv/bin/python -m pytest \
  tests/test_compile_restricted_imports.py tests/test_compile_restricted_builtins.py -q --tb=short
```
