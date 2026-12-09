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

"""UDT/library ``obj.update()`` must not bind a zero-arg free UDF.

``auto_fib_retracement.pine`` defines ``update()`` (zero formals) and calls
``zigZag.update()`` on a ``TradingView/ZigZag`` stub. The compiler used to
lower the method call to ``update(instance)`` — a 1-arg call to the generated
27-parameter UDF — raising ``TypeError: update() missing 27 required positional
arguments`` before the script's own ``runtime.error`` could run.

Interpret raises "Not enough data …". Compile must reach the same runtime
error, not a codegen ``TypeError``. These tests pin both hosts.
"""

from __future__ import annotations

import re

from pathlib import Path

import pytest

from pynescript.compiler.engine import transpile
from pynescript.runtime import Runtime


_REPO = Path(__file__).resolve().parents[1]
_CORPUS = _REPO / "tests" / "data" / "builtin_scripts" / "auto_fib_retracement.pine"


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


def _normalized_error(message: object) -> str | None:
    """Strip host prefixes so interpret/compile messages compare directly."""
    if not message:
        return None
    text = str(message).strip()
    text = re.sub(r"^Compiled Runtime Error:\s*", "", text)
    text = re.sub(r"^Runtime Error at bar [^:]+:\s*", "", text)
    text = re.sub(r"^RuntimeError:\s*", "", text)
    return text.strip() or None


# Mirrors the corpus shape without needing the gitignored ZigZag library:
# a zero-arg free ``update()`` plus an imported stub object whose
# ``pivots.size()`` is 0 (interpret ``_StubLib``) and whose ``update()``
# must not be routed back to the free UDF.
_INLINE = """//@version=6
indicator("udt update collision")
import ns/Lib/1 as lib
update() =>
    z = lib.newInstance()
    if barstate.islast and z.pivots.size() < 2
        runtime.error("Not enough data to calculate UDT update")
    if z.update()
        plot(1.0)
update()
"""


def test_inline_udt_update_matches_interpret_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYNE_COMPILE_DISK_CACHE", "0")
    interp = Runtime(symbol="TEST").run(_INLINE, _bars(), mode="interpret")
    compiled = Runtime(symbol="TEST").run(_INLINE, _bars(), mode="compile")

    assert "error" in interp, "interpret must reach the script runtime.error"
    assert "error" in compiled, "compile must reach the same runtime.error, not TypeError"
    assert "TypeError" not in str(compiled["error"]), compiled["error"]
    assert "missing" not in str(compiled["error"]).lower(), compiled["error"]
    assert _normalized_error(compiled["error"]) == _normalized_error(interp["error"])
    assert "not enough data to calculate udt update" in (_normalized_error(compiled["error"]) or "").lower()


def test_inline_udt_update_emits_no_instance_only_udf_call() -> None:
    """The generated code must not call the zero-arg ``update`` with an arg."""
    code = transpile(_INLINE)
    # The stub field size lowers to 0 (interpret ``_StubLib.size``) so the
    # script's guard can fire.
    assert "0 < 2" in code
    # No ``update(z_arr[...])`` / ``update(instance)`` call site.
    assert re.search(r"\bupdate\(\s*[A-Za-z_][A-Za-z0-9_]*_arr\[", code) is None


def test_zero_arg_udf_and_method_form_still_dispatch() -> None:
    """The gate is narrow: bare zero-arg calls and receiver methods still work."""
    src = """//@version=6
indicator("dispatch")
import ns/Lib/1 as lib
update() =>
    1.0
scale(float this, float k) =>
    this * k
z = lib.newInstance()
plot(update() + scale(close, 2.0))
"""
    interp = Runtime(symbol="TEST").run(src, _bars(), mode="interpret")
    compiled = Runtime(symbol="TEST").run(src, _bars(), mode="compile")
    assert "error" not in interp, interp.get("error")
    assert "error" not in compiled, compiled.get("error")
    assert compiled["series"]["plot_0"] == interp["series"]["plot_0"]


@pytest.mark.skipif(not _CORPUS.is_file(), reason="optional builtin corpus script is absent")
def test_auto_fib_retracement_compile_reaches_interpret_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYNE_COMPILE_DISK_CACHE", "0")
    source = _CORPUS.read_text(encoding="utf-8")
    bars = _bars(500)
    interp = Runtime(symbol="TEST").run(source, bars, mode="interpret")
    compiled = Runtime(symbol="TEST").run(source, bars, mode="compile")

    assert "error" in interp, "interpret must raise the insufficient-pivot error"
    assert "error" in compiled, "compile must raise the same error, not a TypeError"
    assert "TypeError" not in str(compiled["error"]), compiled["error"]
    assert _normalized_error(compiled["error"]) == _normalized_error(interp["error"])
    assert "not enough data to calculate auto fib retracement" in (_normalized_error(compiled["error"]) or "").lower()
