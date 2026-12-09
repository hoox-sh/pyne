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

"""``time()`` / ``time_close()`` ``bars_back`` + ``timeframe_bars_back``.

Pine (October 2025) added ``timeframe_bars_back``: a positive count is the
timestamp of the past bar N bars back on the selected timeframe; a negative
count is the expected timestamp of the bar N bars forward. ``bars_back`` is a
chart-bar shift applied first, then ``timeframe_bars_back``. Both hosts share
``_eval_time_call`` so interpret and compile must return identical series.
"""

from __future__ import annotations

import pytest

from pynescript.runtime import Runtime


# 2024-01-01 00:00 UTC, aligned to the hour and to 15 minutes.
_T0 = 1_704_067_200_000
_STEP_15 = 15 * 60 * 1000
_HOUR = 3_600_000
_DAY = 86_400_000


def _bars_15m(n: int = 8) -> list[dict[str, float]]:
    out: list[dict[str, float]] = []
    for i in range(n):
        c = 100.0 + i
        out.append(
            {
                "time": _T0 + i * _STEP_15,
                "open": c,
                "high": c + 1.0,
                "low": c - 1.0,
                "close": c,
                "volume": 1.0,
            }
        )
    return out


def _run(src: str, bars: list[dict[str, float]], mode: str) -> dict:
    return Runtime(symbol="TBB", timeframe="15").run(src, bars, mode=mode)


def _series(src: str, bars: list[dict[str, float]]) -> dict[str, list[float]]:
    """Run interpret + compile, assert identical keys/values, return interpret."""
    outs = [_run(src, bars, mode) for mode in ("interpret", "compile")]
    for mode, out in zip(("interpret", "compile"), outs, strict=True):
        assert not out.get("error"), (mode, out.get("error"))
    left = {key: [float(v) for v in values] for key, values in outs[0]["series"].items()}
    right = {key: [float(v) for v in values] for key, values in outs[1]["series"].items()}
    assert left.keys() == right.keys()
    for key, values in left.items():
        assert values == right[key], (key, values, right[key])
    return left


def _opens(bars: list[dict[str, float]]) -> list[float]:
    return [float(b["time"]) for b in bars]


def _closes(bars: list[dict[str, float]]) -> list[float]:
    opens = _opens(bars)
    return [*opens[1:], opens[-1] + _DAY]


def _hours(bars: list[dict[str, float]]) -> list[float]:
    return [float(int(t) // _HOUR * _HOUR) for t in _opens(bars)]


_CHART_TF = """//@version=6
indicator("chart timeframe bars back")
plot(time, "bare")
plot(time(timeframe.period, timeframe_bars_back=2), "t_back2")
plot(time(timeframe.period, timeframe_bars_back=-1), "t_fwd1")
plot(time_close(timeframe.period, timeframe_bars_back=2), "tc_back2")
plot(time_close(timeframe.period, timeframe_bars_back=-1), "tc_fwd1")
"""


def test_chart_timeframe_bars_back_both_hosts() -> None:
    bars = _bars_15m()
    got = _series(_CHART_TF, bars)
    opens = _opens(bars)
    closes = _closes(bars)
    assert got["bare"] == opens
    assert got["t_back2"] == [t - 2 * _STEP_15 for t in opens]
    assert got["t_fwd1"] == [t + _STEP_15 for t in opens]
    assert got["tc_back2"] == [t - 2 * _STEP_15 for t in closes]
    assert got["tc_fwd1"] == [t + _STEP_15 for t in closes]


_HTF = """//@version=6
indicator("htf bars back")
plot(time("60"), "h")
plot(time("60", timeframe_bars_back=1), "h_back1")
plot(time("60", timeframe_bars_back=-1), "h_fwd1")
plot(time("60", timeframe_bars_back=3), "h_back3")
plot(time_close("60", timeframe_bars_back=1), "hc_back1")
plot(time_close("60", timeframe_bars_back=-1), "hc_fwd1")
plot(time(timeframe="60", timeframe_bars_back=2), "h_kw")
"""


def test_coarser_timeframe_bars_back_both_hosts() -> None:
    bars = _bars_15m()
    got = _series(_HTF, bars)
    hour = _hours(bars)
    assert got["h"] == hour
    assert got["h_back1"] == [h - _HOUR for h in hour]
    assert got["h_fwd1"] == [h + _HOUR for h in hour]
    assert got["h_back3"] == [h - 3 * _HOUR for h in hour]
    # time_close returns the shifted bucket end: (start - N*width) + width.
    assert got["hc_back1"] == hour
    assert got["hc_fwd1"] == [h + 2 * _HOUR for h in hour]
    assert got["h_kw"] == [h - 2 * _HOUR for h in hour]


_CHART_BARS_BACK = """//@version=6
indicator("chart bars_back")
plot(time, "bare")
plot(time(timeframe.period, bars_back=1), "t_b1")
plot(time(timeframe.period, bars_back=3), "t_b3")
plot(time_close(timeframe.period, bars_back=1), "tc_b1")
plot(time_close(timeframe.period, bars_back=2), "tc_b2")
plot(time(timeframe.period, bars_back=-1), "t_fwd_clamp")
"""


def test_chart_bars_back_both_hosts() -> None:
    bars = _bars_15m()
    got = _series(_CHART_BARS_BACK, bars)
    opens = _opens(bars)
    closes = _closes(bars)

    def at(values: list[float], i: int, back: int) -> float:
        return values[max(0, i - back)]

    assert got["bare"] == opens
    assert got["t_b1"] == [at(opens, i, 1) for i in range(len(opens))]
    assert got["t_b3"] == [at(opens, i, 3) for i in range(len(opens))]
    assert got["tc_b1"] == [at(closes, i, 1) for i in range(len(closes))]
    assert got["tc_b2"] == [at(closes, i, 2) for i in range(len(closes))]
    # A negative chart shift clamps to the current bar (no future samples).
    assert got["t_fwd_clamp"] == opens


_COMBINED = """//@version=6
indicator("combined order")
plot(time("60", bars_back=1, timeframe_bars_back=1), "h_b1_tf1")
plot(time("60", bars_back=1, timeframe_bars_back=-1), "h_b1_tff1")
plot(time_close("60", bars_back=2, timeframe_bars_back=1), "hc_b2_tf1")
plot(time("60", "0930-1600", "UTC", 1, 2), "pos5")
plot(time_close("60", "0930-1600", "UTC", 1, 2), "tc_pos5")
"""


def test_bars_back_applies_before_timeframe_bars_back() -> None:
    """``bars_back`` shifts the chart bar, then the HTF bucket is shifted."""
    bars = _bars_15m()
    got = _series(_COMBINED, bars)
    opens = _opens(bars)
    hour = _hours(bars)

    def shifted_open(i: int, back: int) -> float:
        return opens[max(0, i - back)]

    def shifted_hour(i: int, back: int) -> float:
        return float(int(shifted_open(i, back)) // _HOUR * _HOUR)

    assert got["h_b1_tf1"] == [shifted_hour(i, 1) - _HOUR for i in range(len(opens))]
    assert got["h_b1_tff1"] == [shifted_hour(i, 1) + _HOUR for i in range(len(opens))]
    assert got["hc_b2_tf1"] == [shifted_hour(i, 2) for i in range(len(opens))]
    # 5-arg positional form == bars_back=1, timeframe_bars_back=2.
    assert got["pos5"] == [shifted_hour(i, 1) - 2 * _HOUR for i in range(len(opens))]
    assert got["tc_pos5"] == [shifted_hour(i, 1) - _HOUR for i in range(len(opens))]


def test_na_bars_back_is_ignored() -> None:
    src = """//@version=6
indicator("na")
plot(time("60", timeframe_bars_back=na), "h")
plot(time(timeframe.period, bars_back=na), "t")
"""
    bars = _bars_15m()
    got = _series(src, bars)
    assert got["h"] == _hours(bars)
    assert got["t"] == _opens(bars)


def test_too_many_positional_args_agree() -> None:
    src = '//@version=6\nindicator("t")\nplot(time("60", "0930-1600", "UTC", 1, 2, 3), "t")\n'
    bars = _bars_15m(3)
    details: list[str] = []
    for mode in ("interpret", "compile"):
        out = _run(src, bars, mode)
        assert out.get("error"), (mode, out)
        assert out.get("error_kind") == "runtime", (mode, out)
        assert "extra arguments" in out["error"], (mode, out.get("error"))
        details.append(str(out["error"]).split("RuntimeError: ", 1)[-1])
    assert details[0] == details[1]


def test_foreign_time_lowering_includes_shift_helper() -> None:
    from pynescript.compiler.engine import transpile

    code = transpile(
        '//@version=6\nindicator("t")\n'
        'plot(time("60", bars_back=1, timeframe_bars_back=2))\n'
        'plot(time_close("60", bars_back=1))\n'
    )
    # time("60", ...) shifts time_arr once; time_close("60", ...) shifts both
    # time_arr (bucket base) and time_close_arr (chart close).
    assert code.count("pine_time_shift") == 3
    assert code.count("pine_time_call") == 2


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
