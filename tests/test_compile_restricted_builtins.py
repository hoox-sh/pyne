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

"""Regression: generated modules must resolve the exception classes they emit.

``_exec_generated`` execs generated module text with a curated ``__builtins__``
allowlist. The codegen emits ``except Exception`` (alert truthiness helper and
the realtime order-fill tick path) and ``except (TypeError, ValueError)``
(realtime tick argument normalization). None of those names were on the
allowlist, so the handler itself raised
``NameError: name 'Exception' is not defined`` on the restricted path
(``PYNE_COMPILE_DISK_CACHE=0``, cold cache, or a failed disk-module import).

These tests pin that path and assert the intended handler behaviour instead of
a ``NameError``.
"""

from __future__ import annotations

import pytest

from pynescript.ast.helper import clear_parse_cache
from pynescript.compiler.engine import _exec_generated
from pynescript.compiler.engine import clear_compile_cache
from pynescript.compiler.engine import clear_disk_compile_cache
from pynescript.runtime import Runtime
from pynescript.runtime import host as runtime_host
from pynescript.util.datafeed import MockDataFeed


_PENDING_LIMIT = """//@version=6
strategy("rt pending", overlay=true)
if barstate.isfirst
    strategy.entry("L", strategy.long, limit=95.0)
plot(strategy.position_size, "pos")
"""

_TICK_CANDLES = [
    [1_704_067_200_000 + 4 * 86_400_000, 104.0, 105.0, 96.0, 104.0, 10.0],
    [1_704_067_200_000 + 4 * 86_400_000, 104.0, 105.0, 94.0, 104.0, 20.0],
    [1_704_067_200_000 + 4 * 86_400_000, 104.0, 105.0, 94.0, 104.0, 30.0],
]

_EXCEPT_MODULE = """
def execute_script_compiled(*args, **kwargs):
    try:
        raise ValueError("boom")
    except Exception as exc:
        return ("caught", type(exc).__name__, str(exc))
    return ("missed",)
"""

_TYPED_EXCEPT_MODULE = """
def execute_script_compiled(*args, **kwargs):
    try:
        int("not-a-number")
    except (TypeError, ValueError):
        return "coerced"
    return "uncaught"
"""


def _bars(n: int = 5) -> list[dict[str, float | int]]:
    return [
        {
            "time": 1_704_067_200_000 + i * 86_400_000,
            "open": 100.0 + i,
            "high": 101.0 + i,
            "low": 99.0 + i,
            "close": 100.0 + i,
            "volume": 1000.0,
        }
        for i in range(n)
    ]


def _clear() -> None:
    clear_parse_cache()
    clear_compile_cache()
    clear_disk_compile_cache()
    runtime_host._HOST_COMPILE_CACHE.clear()


@pytest.fixture
def restricted_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the exec path whose curated ``__builtins__`` is in play."""
    monkeypatch.setenv("PYNE_COMPILE_DISK_CACHE", "0")
    _clear()
    yield
    _clear()


def test_exec_generated_resolves_exception_builtin() -> None:
    """Direct exec path (``ir_key=None``) catches ``Exception``, not NameError."""
    compiled = _exec_generated("//@version=6\nindicator('x')\n", _EXCEPT_MODULE, [], object_mode=True)
    assert compiled.execute() == ("caught", "ValueError", "boom")


def test_exec_generated_resolves_typed_exception_builtins() -> None:
    """``except (TypeError, ValueError)`` emitted for tick args also resolves."""
    compiled = _exec_generated("//@version=6\nindicator('x')\n", _TYPED_EXCEPT_MODULE, [], object_mode=True)
    assert compiled.execute() == "coerced"


def test_compile_tick_order_error_under_restricted_builtins(
    monkeypatch: pytest.MonkeyPatch, restricted_module: None
) -> None:
    """Order-fill failures on the cold-cache compile path surface as ``order``."""
    from pynescript.compiler.strategy_broker import CompileStrategyBroker

    real = CompileStrategyBroker.process_pending_orders

    def boom(self, open_=None, high=None, low=None, close=None):
        if low is not None and float(low) <= 94.0:
            raise RuntimeError("compile tick fill boom")
        return real(self, open_=open_, high=high, low=low, close=close)

    monkeypatch.setattr(CompileStrategyBroker, "process_pending_orders", boom)
    out = Runtime(symbol="RT").run(
        _PENDING_LIMIT,
        _bars(5),
        mode="compile",
        realtime_ticks=3,
        data_feed=MockDataFeed(scripted=[list(candle) for candle in _TICK_CANDLES]),
    )
    assert out.get("error_kind") == "order", out
    assert "compile tick fill boom" in str(out.get("error") or "")
    assert "NameError" not in str(out.get("error") or ""), out
