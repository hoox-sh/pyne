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

"""Generic per-bar host columns in compile mode (``aggressor_side``/``bid``/``ask``).

A host supplies named float64 series; a compiled script that reads one gets
``name[__bar_idx]`` or ``na`` when the host omits it. Interpret exposes the
same names per bar so both backends agree. ``aggressor_side`` is 1T-only;
``bid`` / ``ask`` transport on every timeframe.
"""

from __future__ import annotations

import math

from typing import Any

import numpy as np
import pytest

from pynescript.compiler import engine
from pynescript.compiler.engine import compile_script
from pynescript.runtime import Runtime


@pytest.fixture(autouse=True)
def _fresh_compile_cache(monkeypatch: pytest.MonkeyPatch):
    """No disk/process cache across cases — each source compiles fresh."""
    monkeypatch.setenv("PYNE_COMPILE_DISK_CACHE", "0")
    engine.clear_compile_cache()
    yield
    engine.clear_compile_cache()


def _bars(count: int, **extra: object) -> list[dict]:
    """Synthetic OHLCV bars; ``extra`` keys are merged into every bar."""
    out = []
    for i in range(count):
        bar = {
            "time": 1_700_000_000_000 + i * 60_000,
            "open": 100.0 + i,
            "high": 101.0 + i,
            "low": 99.0 + i,
            "close": 100.5 + i,
            "volume": 10.0 + i,
        }
        bar.update(extra)
        out.append(bar)
    return out


def _num(value: object) -> float:
    if value is None:
        return float("nan")
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float("nan")


def _series(out: dict[str, Any], name: str) -> list[float]:
    assert "error" not in out, out.get("error")
    assert "series" in out
    return [_num(v) for v in out["series"][name]]


def _run(src: str, bars: list[dict], mode: str, timeframe: str = "1T", **kwargs: Any) -> dict[str, Any]:
    return Runtime(symbol="TEST", timeframe=timeframe).run(src, bars, mode=mode, **kwargs)


_NUM_SRC = """//@version=6
indicator("host columns")
plot(aggressor_side, "a")
plot(bid, "b")
plot(ask, "k")
"""

# A string local forces object-mode emit (pure-Python bar loop).
_OBJ_SRC = """//@version=6
indicator("host columns obj")
s = "x"
plot(aggressor_side, "a")
plot(bid, "b")
plot(ask, "k")
"""


def _assert_series(actual: list[float], expected: list[float]) -> None:
    assert len(actual) == len(expected)
    for a, e in zip(actual, expected, strict=True):
        if math.isnan(e):
            assert math.isnan(a), (actual, expected)
        else:
            assert a == pytest.approx(e), (actual, expected)


def test_numeric_compile_transports_supplied_columns() -> None:
    """Numeric compile reads the supplied aggressor/bid/ask arrays per bar."""
    bars = _bars(4, aggressor_side=1, bid=10.5, ask=20.5)
    out = _run(_NUM_SRC, bars, "compile")
    _assert_series(_series(out, "a"), [1.0] * 4)
    _assert_series(_series(out, "b"), [10.5] * 4)
    _assert_series(_series(out, "k"), [20.5] * 4)


def test_object_mode_compile_transports_supplied_columns() -> None:
    """Object-mode compile (string local) reads the same host columns."""
    compiled = compile_script(_OBJ_SRC)
    assert compiled.object_mode, "test source must force object mode"
    assert compiled.host_column_names == ("aggressor_side", "ask", "bid")

    bars = _bars(3, aggressor_side=2, bid=11.0, ask=21.0)
    out = _run(_OBJ_SRC, bars, "compile")
    _assert_series(_series(out, "a"), [2.0] * 3)
    _assert_series(_series(out, "b"), [11.0] * 3)
    _assert_series(_series(out, "k"), [21.0] * 3)


def test_missing_extras_are_na() -> None:
    """A script that reads host columns gets na when the host omits them."""
    bars = _bars(3)  # no aggressor_side / bid / ask keys
    out = _run(_NUM_SRC, bars, "compile")
    _assert_series(_series(out, "a"), [math.nan] * 3)
    _assert_series(_series(out, "b"), [math.nan] * 3)
    _assert_series(_series(out, "k"), [math.nan] * 3)


def test_non_1t_ignores_aggressor_but_transports_quotes() -> None:
    """Off 1T, aggressor_side stays na; bid/ask still transport."""
    bars = _bars(3, aggressor_side=1, bid=12.0, ask=22.0)
    out = _run(_NUM_SRC, bars, "compile", timeframe="5")
    _assert_series(_series(out, "a"), [math.nan] * 3)
    _assert_series(_series(out, "b"), [12.0] * 3)
    _assert_series(_series(out, "k"), [22.0] * 3)


@pytest.mark.parametrize("timeframe", ["1T", "5"])
def test_interpret_compile_parity(timeframe: str) -> None:
    """Interpret and compile agree on identical bars for every column."""
    bars = _bars(4, aggressor_side=1, bid=13.0, ask=23.0)
    interp = _run(_NUM_SRC, bars, "interpret", timeframe=timeframe)
    compiled = _run(_NUM_SRC, bars, "compile", timeframe=timeframe)
    for key in ("a", "b", "k"):
        _assert_series(_series(compiled, key), _series(interp, key))


def test_parity_with_sparse_quotes() -> None:
    """Per-bar quote carry-forward matches interpret when keys are missing."""
    bars = _bars(4, aggressor_side=1)
    bars[0]["bid"] = 10.0
    bars[0]["ask"] = 20.0
    bars[2]["bid"] = 30.0
    bars[2]["ask"] = 40.0
    interp = _run(_NUM_SRC, bars, "interpret")
    compiled = _run(_NUM_SRC, bars, "compile")
    for key in ("a", "b", "k"):
        _assert_series(_series(compiled, key), _series(interp, key))


def test_length_mismatch_raises_clear_error() -> None:
    """A supplied host column shorter/longer than OHLCV raises ValueError."""
    compiled = compile_script(
        """//@version=6
indicator("bid only")
plot(bid, "b")
"""
    )
    n = 3
    o = np.arange(n, dtype=np.float64) + 100.0
    with pytest.raises(ValueError, match="extra column 'bid' has length 2"):
        compiled.run(
            o,
            o + 1.0,
            o - 1.0,
            o + 0.5,
            np.ones(n, dtype=np.float64),
            time=np.arange(n, dtype=np.float64) * 60_000.0,
            extra_columns={"bid": np.array([1.0, 2.0])},
        )


def test_unused_extra_column_is_ignored() -> None:
    """Extra keys the script never reads do not affect the result."""
    compiled = compile_script(
        """//@version=6
indicator("bid only")
plot(bid, "b")
"""
    )
    n = 3
    o = np.arange(n, dtype=np.float64) + 100.0
    kwargs = {
        "open_": o,
        "high": o + 1.0,
        "low": o - 1.0,
        "close": o + 0.5,
        "volume": np.ones(n, dtype=np.float64),
        "time": np.arange(n, dtype=np.float64) * 60_000.0,
    }
    out = compiled.run(**kwargs, extra_columns={"bid": np.array([1.0, 2.0, 3.0]), "nope": np.array([9, 9, 9.0])})
    _assert_series(list(out["b"]), [1.0, 2.0, 3.0])


def test_repeated_runs_do_not_leak_stale_extras() -> None:
    """Reusing a cached CompiledScript does not carry a previous run's extras."""
    compiled = compile_script(
        """//@version=6
indicator("bid only")
plot(bid, "b")
"""
    )
    n = 3
    o = np.arange(n, dtype=np.float64) + 100.0
    kwargs = {
        "open_": o,
        "high": o + 1.0,
        "low": o - 1.0,
        "close": o + 0.5,
        "volume": np.ones(n, dtype=np.float64),
        "time": np.arange(n, dtype=np.float64) * 60_000.0,
    }
    first = compiled.run(**kwargs, extra_columns={"bid": np.array([1.0, 2.0, 3.0])})
    second = compiled.run(**kwargs, extra_columns={"bid": np.array([7.0, 8.0, 9.0])})
    third = compiled.run(**kwargs)
    _assert_series(list(first["b"]), [1.0, 2.0, 3.0])
    _assert_series(list(second["b"]), [7.0, 8.0, 9.0])
    _assert_series(list(third["b"]), [math.nan] * n)
