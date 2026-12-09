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

"""November 2026 aggressor detection: ``aggressor_side`` + ``aggressor.*``.

``aggressor_side`` is an ``int`` equal to ``aggressor.buy`` (1) when the
current aggressor is a buyer, ``aggressor.sell`` (2) when a seller, and ``na``
when unknown. It is only meaningful on the ``1T`` tick timeframe; every other
timeframe and any absent/unknown value stays na (never invent a value).
"""

from __future__ import annotations

import math

import pytest

from pynescript.ast import helper
from pynescript.ast.evaluator import NodeLiteralEvaluator
from pynescript.runtime.host import Runtime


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


_SRC = """//@version=6
indicator("aggressor")
plot(aggressor.buy, "buy")
plot(aggressor.sell, "sell")
plot(aggressor_side, "side")
"""


@pytest.mark.parametrize("expression", ["aggressor.buy", "aggressor.sell", "aggressor_side"])
def test_parse_unparse_round_trip(expression: str) -> None:
    """``aggressor.*`` / ``aggressor_side`` survive parse → unparse → reparse."""
    parsed = helper.parse(expression, mode="eval")
    unparsed = helper.unparse(parsed)
    reparsed = helper.parse(unparsed, mode="eval")
    assert helper.unparse(reparsed) == unparsed
    assert expression.replace(" ", "") in unparsed.replace(" ", "")


def test_aggressor_constants_values() -> None:
    """``aggressor.buy`` == 1 and ``aggressor.sell`` == 2."""
    evaluator = NodeLiteralEvaluator()
    assert evaluator.visit(helper.parse("aggressor.buy", mode="eval").body) == 1
    assert evaluator.visit(helper.parse("aggressor.sell", mode="eval").body) == 2


def test_aggressor_side_default_na() -> None:
    """With no host tick data, ``aggressor_side`` is na (``None``)."""
    evaluator = NodeLiteralEvaluator()
    assert evaluator.context["aggressor_side"] is None
    assert evaluator.visit(helper.parse("aggressor_side", mode="eval").body) is None
    assert evaluator.visit(helper.parse("na(aggressor_side)", mode="eval").body) is True


@pytest.mark.parametrize(("value", "expected"), [(1, 1), (2, 2), (None, None)])
def test_host_1t_exposes_bar_aggressor_side(value: int | None, expected: int | None) -> None:
    """On the 1T timeframe a per-bar ``aggressor_side`` dict value is exposed."""
    bars = _bars(4, aggressor_side=value)
    out = Runtime(symbol="TEST", timeframe="1T").run(_SRC, bars, mode="interpret")
    assert "error" not in out, out.get("error")
    assert out["series"]["side"] == [expected] * 4
    assert out["series"]["buy"] == [1] * 4
    assert out["series"]["sell"] == [2] * 4


def test_host_1t_absent_is_na() -> None:
    """A 1T bar without an ``aggressor_side`` key stays na."""
    out = Runtime(symbol="TEST", timeframe="1T").run(_SRC, _bars(3), mode="interpret")
    assert "error" not in out, out.get("error")
    assert out["series"]["side"] == [None] * 3


def test_host_higher_timeframe_ignores_value() -> None:
    """A non-1T timeframe ignores a provided ``aggressor_side`` (stays na)."""
    bars = _bars(3, aggressor_side=1)
    out = Runtime(symbol="TEST", timeframe="5").run(_SRC, bars, mode="interpret")
    assert "error" not in out, out.get("error")
    assert out["series"]["side"] == [None] * 3


def test_compile_constants_lowered_and_side_transports_host_column() -> None:
    """Compile lowers ``aggressor.buy``/``.sell`` to 1/2 and reads the host column.

    ``aggressor_side`` is a generic host column: on 1T the per-bar value is
    transported into the compiled script as ``aggressor_side[__bar_idx]``.
    """
    bars = _bars(3, aggressor_side=1)
    out = Runtime(symbol="TEST", timeframe="1T").run(_SRC, bars, mode="compile")
    assert "error" not in out, out.get("error")
    assert out["series"]["buy"] == [1] * 3
    assert out["series"]["sell"] == [2] * 3
    assert out["series"]["side"] == [1] * 3


def test_compile_side_is_na_without_host_column() -> None:
    """Compile leaves ``aggressor_side`` na when the host supplies no column."""
    out = Runtime(symbol="TEST", timeframe="1T").run(_SRC, _bars(3), mode="compile")
    assert "error" not in out, out.get("error")
    assert out["series"]["buy"] == [1] * 3
    assert out["series"]["sell"] == [2] * 3
    side = out["series"]["side"]
    assert all(v is None or (isinstance(v, float) and math.isnan(v)) for v in side), side
