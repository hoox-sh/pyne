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

"""``.size()`` on a UDT field holding a library stub must match interpret.

Interpret models an unresolved import as ``_StubLib``: any member access or
call returns the stub, and ``size``/``length``/``len`` return ``0``. The
compiler lowers an unknown ``alias.ctor(...)`` to ``np.nan``, so a stub stored
in a real UDT field (``Box.new().s``) or reached through a deeper chain
(``z.a.b.size()``, ``z.getObj().field.size()``) used to lower to
``array_size_value(udt_get_field(...))`` → ``na`` while interpret returned
``0``. These tests pin both hosts for the stub case and pin that a genuinely
``na`` array field stays ``na`` (no broad-brush ``array.size(na) → 0``).
"""

from __future__ import annotations

import pytest

from pynescript.runtime import Runtime


def _bars(n: int = 3) -> list[dict[str, float | int]]:
    return [
        {
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": 1.5,
            "volume": 10.0,
            "time": 1_700_000_000 + i * 86_400,
        }
        for i in range(n)
    ]


def _size_series(src: str, mode: str, monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    """Run *src* and return the ``sz`` plot; ``None`` is Pine ``na``."""
    monkeypatch.setenv("PYNE_COMPILE_DISK_CACHE", "0")
    out = Runtime(symbol="TEST").run(src, _bars(), mode=mode)
    assert "error" not in out, out.get("error")
    values = out["series"]["sz"]
    return list(values.values) if hasattr(values, "values") else list(values)


def _both(src: str, monkeypatch: pytest.MonkeyPatch) -> tuple[list[float | None], list[float | None]]:
    return _size_series(src, "interpret", monkeypatch), _size_series(src, "compile", monkeypatch)


_STUB_IN_UDT = """//@version=6
indicator("stub in udt field")
import ns/Lib/1 as lib
type Box
    float pad = 1.0
    zigzag.ZigZag s = lib.newInstance()
b = Box.new()
plot(b.s.pivots.{alias}(), "sz")
"""

_NESTED_STUB_CHAIN = """//@version=6
indicator("nested stub chain")
import ns/Lib/1 as lib
z = lib.newInstance()
plot(z.pivots.more.{alias}(), "sz")
"""

_STUB_METHOD_RETURN = """//@version=6
indicator("stub method return")
import ns/Lib/1 as lib
z = lib.newInstance()
plot(z.getObj().pivots.{alias}(), "sz")
"""

_SIMPLE_STUB = """//@version=6
indicator("simple stub field")
import ns/Lib/1 as lib
z = lib.newInstance()
plot(z.pivots.{alias}(), "sz")
"""

# Namespace form: ``array.size(stub)``. The stub is an empty collection
# (``__len__`` / ``.size()`` = 0); ``_StubLib.__iter__`` pads to 8 ``None``
# slots for multi-assign unpacking, which used to leak ``8`` into interpret.
_NAMESPACE_ARRAY_SIZE_STUB = """//@version=6
indicator("namespace array.size stub")
import ns/Lib/1 as lib
z = lib.newInstance()
plot(array.size(z.pivots), "sz")
"""

_NAMESPACE_ARRAY_SIZE_STUB_KEYWORD = """//@version=6
indicator("namespace array.size stub keyword")
import ns/Lib/1 as lib
z = lib.newInstance()
plot(array.size(id=z.pivots), "sz")
"""

_NAMESPACE_ARRAY_SIZE_UDT_STUB_FIELD = """//@version=6
indicator("namespace array.size udt stub field")
import ns/Lib/1 as lib
type Box
    float pad = 1.0
    zigzag.ZigZag s = lib.newInstance()
b = Box.new()
plot(array.size(b.s.pivots), "sz")
"""

_METHOD_SIZE_STUB = """//@version=6
indicator("method size stub")
import ns/Lib/1 as lib
z = lib.newInstance()
plot(z.pivots.{alias}(), "sz")
"""


def test_namespace_array_size_stub_matches_method(monkeypatch: pytest.MonkeyPatch) -> None:
    """``array.size(stub)`` = 0 on both hosts, matching ``stub.size()``.

    Regression for the residual 8-vs-na divergence: interpret's ``_StubLib``
    ``__iter__`` pads to 8 for unpacking, which leaked ``8`` into the namespace
    form while compile lowered the stub to ``na``. Both now match the method
    form's established ``0`` (empty collection) semantics.
    """
    interp_ns, compiled_ns = _both(_NAMESPACE_ARRAY_SIZE_STUB, monkeypatch)
    assert interp_ns == [0, 0, 0]
    assert compiled_ns == interp_ns
    # Method form must stay 0 on both hosts (the semantics we mirror).
    interp_m, compiled_m = _both(_METHOD_SIZE_STUB.format(alias="size"), monkeypatch)
    assert interp_m == [0, 0, 0]
    assert compiled_m == interp_m


def test_namespace_array_size_stub_keyword_matches_interpret(monkeypatch: pytest.MonkeyPatch) -> None:
    """``array.size(id=stub)`` — keyword arg form — is 0 on both hosts."""
    interp, compiled = _both(_NAMESPACE_ARRAY_SIZE_STUB_KEYWORD, monkeypatch)
    assert interp == [0, 0, 0]
    assert compiled == interp


def test_namespace_array_size_udt_stub_field_matches_interpret(monkeypatch: pytest.MonkeyPatch) -> None:
    """``array.size(b.s.pivots)`` — stub reached via a real UDT field — is 0 on both."""
    interp, compiled = _both(_NAMESPACE_ARRAY_SIZE_UDT_STUB_FIELD, monkeypatch)
    assert interp == [0, 0, 0]
    assert compiled == interp


@pytest.mark.parametrize("alias", ["size", "length", "len"])
def test_stub_field_in_udt_size_matches_interpret(alias: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stub seeded into a real UDT field is 0 on both hosts (card case)."""
    interp, compiled = _both(_STUB_IN_UDT.format(alias=alias), monkeypatch)
    assert interp == [0, 0, 0]
    assert compiled == interp


@pytest.mark.parametrize("alias", ["size", "length", "len"])
def test_nested_stub_chain_size_matches_interpret(alias: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """``z.pivots.more.size()`` walks a deeper stub chain; still 0."""
    interp, compiled = _both(_NESTED_STUB_CHAIN.format(alias=alias), monkeypatch)
    assert interp == [0, 0, 0]
    assert compiled == interp


@pytest.mark.parametrize("alias", ["size", "length", "len"])
def test_stub_method_return_size_matches_interpret(alias: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """``z.getObj().pivots.size()`` — a stub call returns a stub; still 0."""
    interp, compiled = _both(_STUB_METHOD_RETURN.format(alias=alias), monkeypatch)
    assert interp == [0, 0, 0]
    assert compiled == interp


@pytest.mark.parametrize("alias", ["size", "length", "len"])
def test_simple_stub_field_size_still_zero(alias: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Guard the pre-existing one-level stub fix (no regression)."""
    interp, compiled = _both(_SIMPLE_STUB.format(alias=alias), monkeypatch)
    assert interp == [0, 0, 0]
    assert compiled == interp


@pytest.mark.parametrize("access", ["b.xs.size()", "b.xs.length()", "b.xs.len()", "array.size(b.xs)"])
def test_real_na_udt_array_field_stays_na(access: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A genuinely ``na`` array field is ``na`` in both hosts (not broad-brushed to 0)."""
    src = f"""//@version=6
indicator("real na field")
type Box
    array<int> xs
b = Box.new()
plot({access}, "sz")
"""
    interp, compiled = _both(src, monkeypatch)
    assert interp == [None, None, None]
    assert compiled == interp


def test_real_empty_udt_array_field_is_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: an initialized empty array field is 0 on both hosts."""
    src = """//@version=6
indicator("empty array field")
type Box
    array<int> xs = array.new<int>()
b = Box.new()
plot(b.xs.size(), "sz")
"""
    interp, compiled = _both(src, monkeypatch)
    assert interp == [0, 0, 0]
    assert compiled == interp
