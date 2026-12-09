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

"""Regression: alert codegen must not call builtins missing from the compiled module.

``_emit_alert_call`` used to pass
``locals().get("__isconfirmed", True)`` as the confirmed flag. When the disk
module cache is unavailable (``PYNE_COMPILE_DISK_CACHE=0``, a cold cache, or a
failed import), ``_exec_generated`` execs the module with a restricted
``__builtins__`` that deliberately omits ``locals``/``globals``/``eval``/… so
user-derived Pine code cannot introspect the host. Every alert script then
raised ``NameError: name 'locals' is not defined`` at run time.

``__isconfirmed`` is a real bar-loop local (seeded by
``_emit_barstate_flag_inits`` and updated per realtime tick) and a trailing
context param for UDFs (``_BARSTATE_CTX``). The fix references it directly, so
these tests force the restricted-builtins path and assert compile/interpret
agreement on the fired condition and ``barstate.isconfirmed`` semantics.
"""

from __future__ import annotations

from typing import Any

import pytest

from pynescript.ast.helper import clear_parse_cache
from pynescript.compiler.engine import clear_compile_cache
from pynescript.compiler.engine import clear_disk_compile_cache
from pynescript.compiler.engine import transpile
from pynescript.runtime import Runtime
from pynescript.runtime import host as runtime_host


def _bars(n: int = 6) -> list[dict[str, float | int]]:
    out: list[dict[str, float | int]] = []
    for i in range(n):
        c = 100.0 + i
        up = i % 2 == 0
        o = c - 0.5 if up else c + 1.0
        out.append(
            {
                "time": 1_700_000_000_000 + i * 60_000,
                "open": o,
                "high": max(o, c) + 1.0,
                "low": min(o, c) - 1.0,
                "close": c,
                "volume": 1000.0 + i,
            }
        )
    return out


def _clear() -> None:
    clear_parse_cache()
    clear_compile_cache()
    clear_disk_compile_cache()
    runtime_host._HOST_COMPILE_CACHE.clear()


def _run_dual(src: str, bars: list[dict[str, float | int]]) -> tuple[dict[str, Any], dict[str, Any]]:
    _clear()
    interp = Runtime(symbol="ALRT").run(src, bars, mode="interpret")
    assert "error" not in interp, interp.get("error")
    compiled = Runtime(symbol="ALRT").run(src, bars, mode="compile")
    assert "error" not in compiled, compiled.get("error")
    return interp, compiled


def _alert_core(a: dict[str, Any]) -> dict[str, Any]:
    return {
        "message": a.get("message"),
        "freq": a.get("freq"),
        "bar_index": a.get("bar_index"),
        "time": a.get("time"),
        "source": a.get("source"),
        "title": a.get("title"),
    }


@pytest.fixture
def restricted_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the exec path whose ``__builtins__`` omits ``locals``.

    With the disk cache enabled ``_import_disk_module`` imports the generated
    file as a normal module (full builtins) and the old bug stayed hidden. The
    restricted path is the production fallback, so pin it explicitly.
    """
    monkeypatch.setenv("PYNE_COMPILE_DISK_CACHE", "0")
    _clear()
    yield
    _clear()


def test_transpile_never_emits_forbidden_builtins() -> None:
    bar_loop = """//@version=6
indicator("a")
alert("hello", alert.freq_all)
alertcondition(barstate.isconfirmed, "Conf", "confirmed")
plot(close)
"""
    udf = """//@version=6
indicator("u")
f(x) =>
    alert("from-udf", alert.freq_all)
    x > 0
if f(close)
    plot(close)
"""
    for src in (bar_loop, udf):
        _clear()
        code = transpile(src)
        assert "locals(" not in code
        assert "globals(" not in code
        assert "__isconfirmed" in code


def test_bar_loop_alerts_under_restricted_builtins(restricted_module: None) -> None:
    src = """//@version=6
indicator("a")
alert("hello", alert.freq_all)
alertcondition(barstate.isconfirmed, "Conf", "confirmed")
plot(close)
"""
    bars = _bars()
    interp, compiled = _run_dual(src, bars)
    calerts = list(compiled.get("alerts") or [])
    ialerts = list(interp.get("alerts") or [])
    assert calerts, "compile must export alert()/alertcondition() firings"
    assert [_alert_core(a) for a in calerts] == [_alert_core(a) for a in ialerts]
    # alert(freq_all) + alertcondition(confirmed) fire once per historical bar.
    assert len(calerts) == 2 * len(bars)
    assert [a["bar_index"] for a in calerts] == [i for i in range(len(bars)) for _ in range(2)]
    assert [a["source"] for a in calerts] == ["alert", "alertcondition"] * len(bars)


def test_alert_inside_udf_under_restricted_builtins(restricted_module: None) -> None:
    src = """//@version=6
indicator("u")
emit(x) =>
    alert("from-udf", alert.freq_all)
    x > 0
if emit(close)
    plot(close)
"""
    bars = _bars()
    interp, compiled = _run_dual(src, bars)
    calerts = list(compiled.get("alerts") or [])
    ialerts = list(interp.get("alerts") or [])
    assert calerts
    assert all(a.get("message") == "from-udf" for a in calerts)
    assert [_alert_core(a) for a in calerts] == [_alert_core(a) for a in ialerts]
    assert [a["bar_index"] for a in calerts] == list(range(len(bars)))


def test_barstate_isconfirmed_semantics_agree(restricted_module: None) -> None:
    src = """//@version=6
indicator("sem")
alert("close", alert.freq_once_per_bar_close)
alertcondition(barstate.isconfirmed, "Conf", "confirmed")
alertcondition(not barstate.isconfirmed, "Unconf", "unconfirmed")
plot(close)
"""
    bars = _bars()
    interp, compiled = _run_dual(src, bars)
    calerts = list(compiled.get("alerts") or [])
    ialerts = list(interp.get("alerts") or [])
    assert [_alert_core(a) for a in calerts] == [_alert_core(a) for a in ialerts]
    # Historical bars are all confirmed: the unconfirmed branch never fires and
    # the once-per-bar-close alert is not suppressed.
    assert {a.get("title") for a in calerts if a["source"] == "alertcondition"} == {"Conf"}
    assert len([a for a in calerts if a["source"] == "alertcondition"]) == len(bars)
    assert len([a for a in calerts if a["source"] == "alert"]) == len(bars)
    assert [a["bar_index"] for a in calerts if a["source"] == "alertcondition"] == list(range(len(bars)))
