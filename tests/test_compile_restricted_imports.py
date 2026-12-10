# Copyright (C) 2024-2026 jango_blockchained
#
# This file is part of pynescript.
#
# pynescript is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# pynescript is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with pynescript.  If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Audit pin: the compile pipeline's import surface is fixed by the compiler.

``_exec_generated`` execs generated modules with a curated ``__builtins__``
that includes ``__import__`` (required by the fixed ``import`` statements the
emitter writes). These tests pin the audit's two conclusions:

1. Every ``import`` / ``from`` line in generated code is one of a fixed literal
   set chosen by the emitter. No Pine source, library namespace/name/alias,
   ``input.string`` value, or ``request.*`` string is ever interpolated into an
   import argument.
2. A Pine script that tries to call ``__import__`` (bare, assigned, or hidden in
   a string) cannot make the emitter produce an ``__import__`` call; the
   unknown-call lowering turns it into an inert stub. The allowlisted
   ``__import__`` is therefore not reachable from user-controlled Pine.

Audit: ``docs/security/restricted_exec_builtins_audit_2026-12-10.md``.
"""

from __future__ import annotations

import ast as py_ast
import sys

import numpy as np
import pytest

from pynescript.ast.helper import clear_parse_cache
from pynescript.compiler.engine import _RESTRICTED_BUILTINS
from pynescript.compiler.engine import CompileLoadError
from pynescript.compiler.engine import _exec_generated
from pynescript.compiler.engine import _import_disk_module
from pynescript.compiler.engine import _transpile_once
from pynescript.compiler.engine import clear_compile_cache
from pynescript.compiler.engine import clear_disk_compile_cache
from pynescript.compiler.engine import transpile
from pynescript.runtime import Runtime
from pynescript.runtime import host as runtime_host


# Every import line the emitter can write (compiler.py:1415-1483). A new entry
# here must be a deliberate compiler change, not user data.
_FIXED_IMPORTS = frozenset(
    {
        "import numpy as np",
        "import numba",
        "from pynescript.compiler.numba_builtins import *",
        "from pynescript.util.datafeed import poll_forming_ohlcv",
        "from pynescript.compiler.strategy_broker import CompileStrategyBroker",
        "from pynescript.compiler.strategy_broker import StrategyOrderError",
        "from pynescript.ast.evaluator.builtins.alerts import AlertEvent",
        "from pynescript.ast.evaluator.builtins.alerts import FREQ_ALL",
        "from pynescript.ast.evaluator.builtins.alerts import FREQ_ONCE_PER_BAR_CLOSE",
        "from pynescript.ast.evaluator.builtins.alerts import normalize_alert_freq",
    }
)

_NUMERIC = '//@version=6\nindicator("x")\nplot(ta.sma(close, 3))\n'
_OBJECT = '//@version=6\nindicator("x")\ntype P\n    float x\np = P.new(1.0)\nplot(p.x)\n'
_STRATEGY = '//@version=6\nstrategy("s")\nif barstate.isfirst\n    strategy.entry("L", strategy.long)\nplot(strategy.position_size)\n'
_ALERTS = '//@version=6\nindicator("x")\nalert("hi")\nplot(close)\n'

_LIB_SRC = """//@version=6
library("Lib")
export add(float a, float b) =>
    a + b
"""
_LIB_CONSUMER = """//@version=6
indicator("inline lib")
import ns/Lib/1 as lib
plot(lib.add(close, 1.0), "sum")
"""

_CANARY = "_pyne_restricted_import_canary"


def _imports(code: str) -> list[str]:
    return [ln.strip() for ln in code.splitlines() if ln.strip().startswith(("import ", "from "))]


def _emitted_call_names(code: str) -> set[str]:
    """Return the names of functions actually *called* in generated code.

    Walks the parsed Python AST so occurrences inside string literals (e.g.
    ``'__import__("os")'``) are ignored. This distinguishes a real call from a
    data string that merely mentions one.
    """
    tree = py_ast.parse(code)
    names: set[str] = set()
    for node in py_ast.walk(tree):
        if not isinstance(node, py_ast.Call):
            continue
        func = node.func
        if isinstance(func, py_ast.Name):
            names.add(func.id)
        elif isinstance(func, py_ast.Attribute):
            names.add(func.attr)
    return names


def _arrays(n: int = 4) -> tuple[np.ndarray, ...]:
    close = np.arange(100.0, 100.0 + n, dtype=np.float64)
    return (
        close - 1.0,  # open
        close + 1.0,  # high
        close - 1.0,  # low
        close,  # close
        np.ones(n),  # volume
        np.arange(1_700_000_000_000, 1_700_000_000_000 + n * 60_000, 60_000, dtype=np.float64),
    )


def _bars(n: int = 4) -> list[dict[str, float | int]]:
    return [
        {
            "open": 100.0 + i,
            "high": 101.0 + i,
            "low": 99.0 + i,
            "close": 100.5 + i,
            "volume": 1000.0 + i,
            "time": 1_700_000_000_000 + i * 60_000,
        }
        for i in range(n)
    ]


def _compile_object(src: str):
    code, titles, kinds, _obj, attrs = _transpile_once(src, force_object_mode=True)
    return _exec_generated(src, code, titles, True, plot_kinds=kinds, plot_attrs=attrs), code


def _clear() -> None:
    clear_parse_cache()
    clear_compile_cache()
    clear_disk_compile_cache()
    runtime_host._HOST_COMPILE_CACHE.clear()


@pytest.fixture
def restricted_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the cold exec path whose curated ``__builtins__`` is in play."""
    monkeypatch.setenv("PYNE_COMPILE_DISK_CACHE", "0")
    _clear()
    yield
    _clear()


# --------------------------------------------------------------------------
# 1. The import surface is a fixed literal set.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("src", "libraries"),
    [
        (_NUMERIC, None),
        (_OBJECT, None),
        (_STRATEGY, None),
        (_ALERTS, None),
        (_LIB_CONSUMER, [{"namespace": "ns", "name": "Lib", "version": 1, "source": _LIB_SRC}]),
    ],
    ids=["numeric", "object", "strategy", "alerts", "library"],
)
def test_generated_import_lines_are_fixed_literals(src: str, libraries: list[dict] | None) -> None:
    if libraries is None:
        code = transpile(src)
    else:
        code, *_ = _transpile_once(src, libraries=libraries)
    imports = _imports(code)
    assert imports, "expected at least one import line"
    unknown = sorted(set(imports) - _FIXED_IMPORTS)
    assert not unknown, f"non-fixed import line(s) reached generated code: {unknown}"


# --------------------------------------------------------------------------
# 2. User-controlled Pine cannot emit an __import__ / getattr call.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "src",
    [
        # bare call as a statement
        f'//@version=6\nindicator("x")\n__import__("{_CANARY}")\nplot(close)\n',
        # assigned call
        f'//@version=6\nindicator("x")\nx = __import__("{_CANARY}")\nplot(close)\n',
        # object-graph traversal attempt
        '//@version=6\nindicator("x")\nx = getattr(close, "__class__")\nplot(close)\n',
        '//@version=6\nindicator("x")\nx = str.__class__\nplot(close)\n',
    ],
    ids=["bare-call", "assigned-call", "getattr", "dunder-attr"],
)
def test_pine_unknown_dunder_call_is_not_emitted(src: str) -> None:
    code = transpile(src)
    calls = _emitted_call_names(code)
    assert "__import__" not in calls, code
    assert "getattr" not in calls, code
    assert "eval" not in calls, code
    assert "exec" not in calls, code


def test_pine_bare_dunder_name_is_an_array_lookup_not_the_builtin() -> None:
    code = transpile('//@version=6\nindicator("x")\nx = __import__\nplot(close)\n')
    assert "__import___arr" in code
    assert "__import__" not in _emitted_call_names(code)


@pytest.mark.parametrize(
    "src",
    [
        '//@version=6\nindicator("x")\ns = input.string("__import__(\'os\')")\nplot(close)\n',
        '//@version=6\nindicator("x")\ns = "__import__(\'os\')"\nplot(close)\n',
        '//@version=6\nindicator("x")\ns = request.security("__import__(\'os\')", "D", close)\nplot(close)\n',
    ],
    ids=["input-string", "literal", "request-security"],
)
def test_user_strings_that_mention_import_never_become_calls(src: str) -> None:
    code = transpile(src)
    assert "__import__" not in _emitted_call_names(code), code


@pytest.mark.parametrize(
    "src",
    [
        '//@version=6\nindicator("x")\ns = input.string("__import__(\'os\')")\nplot(close)\n',
        '//@version=6\nindicator("x")\ns = "__import__(\'os\')"\nplot(close)\n',
    ],
    ids=["input-string", "literal"],
)
def test_import_text_survives_as_quoted_constant(src: str) -> None:
    """A string that mentions an import stays a ``repr()``-quoted constant."""
    code = transpile(src)
    constants = {
        n.value for n in py_ast.walk(py_ast.parse(code)) if isinstance(n, py_ast.Constant) and isinstance(n.value, str)
    }
    assert any("__import__" in c for c in constants), code


def test_pine_import_attempt_is_inert_under_restricted_exec() -> None:
    src = f'//@version=6\nindicator("x")\nx = __import__("{_CANARY}")\nplot(close)\n'
    compiled, code = _compile_object(src)
    assert "__import__" not in _emitted_call_names(code)
    # Exec defines the module; execute runs the lowered stub. A real
    # __import__("canary") would raise ModuleNotFoundError at this point.
    compiled.execute(*_arrays())
    assert _CANARY not in sys.modules


def test_hostile_library_namespace_cannot_reach_import() -> None:
    src = '//@version=6\nindicator("x")\nimport os/os/1 as o\nplot(close)\n'
    code = transpile(src)
    assert "__import__" not in _emitted_call_names(code)
    assert not (set(_imports(code)) - _FIXED_IMPORTS)


# --------------------------------------------------------------------------
# 3. The curated allowlist rejects capability names.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expr",
    [
        "open('/etc/passwd')",
        "exec('1')",
        "eval('1')",
        "compile('1', '<s>', 'eval')",
        "globals()",
        "locals()",
        "vars()",
        "breakpoint()",
    ],
)
def test_restricted_builtins_reject_capability_names(expr: str) -> None:
    module = f"def execute_script_compiled(*a, **k):\n    return {expr}\n"
    compiled = _exec_generated("//@version=6\nindicator('x')\n", module, [], object_mode=True)
    with pytest.raises(NameError):
        compiled.execute()


# --------------------------------------------------------------------------
# 4. Legitimate import paths still work.
# --------------------------------------------------------------------------


def test_legitimate_strategy_import_resolves_under_restricted_exec(restricted_module: None) -> None:
    code, titles, kinds, _obj, attrs = _transpile_once(_STRATEGY, force_object_mode=True)
    assert "from pynescript.compiler.strategy_broker import StrategyOrderError" in code
    compiled = _exec_generated(_STRATEGY, code, titles, True, plot_kinds=kinds, plot_attrs=attrs)
    assert callable(compiled.execute)


def test_legitimate_strategy_compile_path_still_runs(restricted_module: None) -> None:
    out = Runtime(symbol="TEST").run(_STRATEGY, _bars(), mode="compile")
    assert "error" not in out, out.get("error")


def test_legitimate_library_inline_still_runs(restricted_module: None) -> None:
    libraries = [{"namespace": "ns", "name": "Lib", "version": 1, "source": _LIB_SRC}]
    out = Runtime(symbol="TEST").run(_LIB_CONSUMER, _bars(), mode="compile", libraries=libraries)
    assert "error" not in out, out.get("error")
    assert out["series"]["sum"] == [101.5, 102.5, 103.5, 104.5]


def test_restricted_exec_load_error_is_typed() -> None:
    """Sanity: a genuinely broken generated module still raises CompileLoadError."""
    with pytest.raises(CompileLoadError):
        _exec_generated("//@version=6\nindicator('x')\n", "def broken(:\n", [], object_mode=True)


# --------------------------------------------------------------------------
# 5. The default-on disk-module loader uses the same curated allowlist.
#
# The disk cache is on by default (``PYNE_COMPILE_DISK_CACHE=1``). It loads the
# *same* compiler-derived module text through ``importlib`` instead of ``exec``.
# Importlib injects the full builtins unless the module dict already has one, so
# these tests pin that both loaders share ``_RESTRICTED_BUILTINS`` and that the
# fixed imports still resolve under the restricted disk path.
# --------------------------------------------------------------------------

_FORBIDDEN_BUILTINS = ("open", "exec", "eval", "compile", "globals", "locals", "vars", "breakpoint")


@pytest.fixture
def disk_module(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the default-on disk-module path with an isolated cache dir."""
    monkeypatch.setenv("PYNE_COMPILE_DISK_CACHE", "1")
    monkeypatch.setenv("PYNE_COMPILE_CACHE_DIR", str(tmp_path))
    _clear()
    yield
    _clear()


@pytest.mark.parametrize("name", _FORBIDDEN_BUILTINS)
def test_disk_module_loader_rejects_capability_names(disk_module: None, name: str) -> None:
    module = f"def execute_script_compiled(*a, **k):\n    return {name}\n"
    fn = _import_disk_module(f"disk-reject-{name}", module, object_mode=True)
    assert fn is not None, "disk loader should import a well-formed module"
    with pytest.raises(NameError):
        fn()


def test_disk_module_cache_hit_keeps_restricted_builtins(disk_module: None) -> None:
    module = "def execute_script_compiled(*a, **k):\n    return open\n"
    ir_key = "disk-hit-key"
    first = _import_disk_module(ir_key, module, object_mode=True)
    second = _import_disk_module(ir_key, module, object_mode=True)  # warm disk cache hit
    assert first is not None and second is not None
    for fn in (first, second):
        assert set(fn.__globals__["__builtins__"]) == set(_RESTRICTED_BUILTINS)
        with pytest.raises(NameError):
            fn()


def test_disk_and_cold_loaders_share_allowlist(disk_module: None) -> None:
    module = "def execute_script_compiled(*a, **k):\n    return 1\n"
    disk_fn = _import_disk_module("shared-allowlist", module, object_mode=True)
    cold = _exec_generated("//@version=6\nindicator('x')\n", module, [], object_mode=True)
    assert disk_fn is not None
    disk_builtins = set(disk_fn.__globals__["__builtins__"])
    cold_builtins = set(cold.execute.__globals__["__builtins__"])
    assert disk_builtins == cold_builtins == set(_RESTRICTED_BUILTINS)
    assert not (disk_builtins & set(_FORBIDDEN_BUILTINS))


@pytest.mark.parametrize(
    ("src", "object_mode"),
    [
        (_NUMERIC, False),
        (_OBJECT, True),
        (_STRATEGY, True),
        (_ALERTS, True),
    ],
    ids=["numeric", "object", "strategy", "alerts"],
)
def test_disk_module_loader_resolves_fixed_imports(disk_module: None, src: str, object_mode: bool) -> None:
    """The fixed import surface (numpy/numba/strategy/alerts) works when restricted."""
    code, _titles, _kinds, _obj, _attrs = _transpile_once(src, force_object_mode=object_mode)
    ir_key = f"disk-fixed-{object_mode}-{abs(hash(code)):x}"
    fn = _import_disk_module(ir_key, code, object_mode=object_mode)
    assert fn is not None, "fixed imports must resolve under the restricted disk loader"
    assert callable(fn)


def test_disk_path_legitimate_imports_run_and_cache_hit_matches(disk_module: None) -> None:
    first = Runtime(symbol="TEST").run(_NUMERIC, _bars(), mode="compile")
    assert "error" not in first, first.get("error")
    # Drop in-process caches but keep the disk IR so the second run rehydrates
    # through the disk-module loader (warm cache hit).
    clear_compile_cache()
    runtime_host._HOST_COMPILE_CACHE.clear()
    second = Runtime(symbol="TEST").run(_NUMERIC, _bars(), mode="compile")
    assert "error" not in second, second.get("error")
    assert second["series"] == first["series"]
