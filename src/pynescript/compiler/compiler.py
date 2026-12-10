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

"""Pine AST → Python/Numba source emitter.

Two backends (selected by :class:`CompilerVisitor` while walking the tree):

- **numeric** (default): module imports ``numba_builtins``, emits
  ``@numba.njit(cache=False) def execute_script_compiled(...)`` with a
  float64 bar loop. Plot results return as a **tuple** of series (host packs
  titles). Requires Numba at compile/load time.
- **object**: pure-Python bar loop when UDT, map, drawing, strategy, string/
  color series, library imports, or :attr:`force_object_mode` appear. Still
  star-imports :mod:`pynescript.compiler.numba_builtins` (``safe_*``, matrix,
  ``na_num``, non-jitted TA). Returns a **dict** (plots + ``__drawings`` /
  strategy extras).

Host packing / contracts
------------------------
- Generated entry point is always
  ``execute_script_compiled(open, high, low, close, vol, time)`` — the host
  is :mod:`pynescript.compiler.engine` (synthetic ``bar*60_000`` ms when time
  omitted; Runtime passes real OHLCV bar-open ms). Object-mode adds optional
  ``rt_first=None, rt_ticks=1, data_feed=None, feed_symbol="", data_provider=None``
  kwargs (defaults keep 6-arg calls valid).
- ``request.security`` / ``security``: same-symbol allowlisted HTF OHLCV /
  ``close[1]`` / simple ``ta.*`` resample in object mode (interpret helpers);
  same-TF / LTF simple OHLCV still passthrough. Foreign tickers and complex
  numeric expressions emit ``na`` (no close-as-dividend / unpack-as-chart
  invention). A UDT / object-handle expression is passed through as a stub
  handle (never ``float`` / ``na``).
- nopython fallback: engine re-visits with ``force_object_mode=True`` after a
  TypingError warm-up; this module only implements the emit switch.
- UDF series state lives in ``__st_{func}_{local}`` arrays; free chart series
  and fixed TA state (``__ema0_st``, …) are passed as explicit params (njit
  forbids free vars / closures).
- Pine ``na`` / ``None`` in object-mode arithmetic goes through :meth:`_na_wrap_num`
  → ``na_num``; history uses :meth:`_history_subscript` (NaN-safe int offsets).

This file is large by design (per-namespace call lowering). Prefer documenting
entry points and non-obvious helpers — not every ``visit_*`` leaf.
"""

from __future__ import annotations

import ast as py_ast
import copy
import keyword
import math
import re

from typing import Any

from pynescript.ast import node as ast
from pynescript.ast.evaluator.builtins.plot_params import WIRE_BOOL_PARAMS
from pynescript.ast.evaluator.builtins.plot_params import WIRE_DEFAULTS
from pynescript.ast.evaluator.builtins.plot_params import WIRE_FLOAT_PARAMS
from pynescript.ast.evaluator.builtins.plot_params import WIRE_INT_PARAMS
from pynescript.ast.evaluator.builtins.plot_params import param_index
from pynescript.ast.visitor import NodeVisitor
from pynescript.compiler.helpers import _fold_int_attr
from pynescript.compiler.helpers import _is_chart_point_namespace
from pynescript.compiler.helpers import _iter_child_values
from pynescript.host_columns import HOST_COLUMN_NAMES
from pynescript.host_columns import host_column_array_name


# Generated array names for host-supplied per-bar columns. Treated like chart
# OHLCV inputs: never allocated as locals, always function parameters.
_HOST_COLUMN_ARRS = frozenset(host_column_array_name(name) for name in HOST_COLUMN_NAMES)


_NS = frozenset(
    {
        "ta",
        "math",
        "str",
        "array",
        "matrix",
        "map",
        "syminfo",
        "timeframe",
        "color",
        "plot",
        "strategy",
        "input",
        "label",
        "line",
        "box",
        "table",
        "polyline",
        "linefill",
        "chart",
        "hline",
        "bgcolor",
        "barcolor",
        "fill",
        "request",
        "console",
        "runtime",
        "barmerge",
        "barstate",
        "complex",
        "footprint",
        "volume_row",
    }
)

# Constant-folded AXIS plot attrs: per-kind wire params (canonical order) and
# positional fallbacks beyond param_index() (plot(series, title, color,
# linewidth, style, …)).
_PLOT_ATTR_SPECS: dict[str, tuple[str, ...]] = {
    "plot": ("trackprice", "histbase", "offset", "join", "editable", "show_last", "linewidth", "style", "display"),
    # hline color/linestyle are visual metadata; numeric mode synthesizes the
    # per-bar drawing events after the JIT loop, so they must survive here.
    "hline": ("editable", "linewidth", "display", "color", "linestyle"),
    "bgcolor": ("offset", "editable", "show_last"),
    "barcolor": ("offset", "editable", "show_last"),
    "plotshape": ("offset", "editable", "show_last"),
    "plotchar": ("offset", "editable", "show_last"),
}
_PLOT_ATTR_FALLBACK_IDX: dict[str, int] = {"linewidth": 3, "style": 4}
_MAX_FOLD_EXPR_LEN = 128

# Pine ``size.*`` tokens are integers in interpret plot_meta (base.py maps
# size.small → 10). The compiler visits the token as its string suffix, so
# numeric plotshape synthesis restores the same wire values.
_PLOTSHAPE_SIZE_VALUES: dict[str, int | str] = {
    "auto": "auto",
    "tiny": 8,
    "small": 10,
    "normal": 12,
    "large": 16,
    "huge": 20,
}

# Pine display.* constants — bitfield values.
_PINE_DISPLAY_CONSTANTS: dict[str, int] = {
    "display.none": 0,
    "display.pane": 1,
    "display.data_window": 2,
    "display.price_scale": 4,
    "display.status_line": 8,
    "display.all": 15,
    # Stripped forms (compiler resolves display.data_window → "data_window").
    "none": 0,
    "pane": 1,
    "data_window": 2,
    "price_scale": 4,
    "status_line": 8,
    "all": 15,
}

# Visual kinds whose plot_meta comes from __drawings events (not visitor.plots):
# constant-folded wire attrs are appended to their event dicts in _emit_drawing.
_VISUAL_EVENT_FOLD_KINDS = frozenset({"bgcolor", "barcolor", "plotshape", "plotchar"})


# Fundamentals / currency / adjustment namespaces. Member access must not
# become a dead series identifier (``dividends_arr_future_amount``).
_STUB_NS = frozenset(
    {
        "dividends",
        "earnings",
        "splits",
        "currency",
        "adjustment",
        "backadjustment",
        "settlement_as_close",
    }
)

# Pine type names used as values (TV undeclared-identifier fixtures).
_BARE_TYPE_NAMES = frozenset(
    {
        "int",
        "float",
        "bool",
        "string",
        "series",
        "simple",
        "const",
        "void",
    }
)

# Bare color identifiers (v3/v4 style: plot(..., color=green))
_COLOR_NAMES = frozenset(
    {
        "red",
        "green",
        "blue",
        "white",
        "black",
        "gray",
        "grey",
        "orange",
        "purple",
        "yellow",
        "aqua",
        "lime",
        "maroon",
        "navy",
        "olive",
        "silver",
        "teal",
        "fuchsia",
    }
)

# Pine identifiers that collide with Python builtins used in emitted code
# (e.g. param `len` shadows `len(buffer)` inside array.get emission).
_PY_RESERVED = frozenset(
    {
        "len",
        "max",
        "min",
        "sum",
        "abs",
        "round",
        "int",
        "float",
        "bool",
        "str",
        "list",
        "dict",
        "set",
        "type",
        "id",
        "open",
        "input",
        "map",
        "filter",
        "range",
        "all",
        "any",
        "zip",
        "sorted",
        "reversed",
        "enumerate",
        "print",
        "format",
        "pow",
        "hash",
        "vars",
        "dir",
        "next",
        "iter",
        "slice",
        "callable",
        "super",
        "object",
        "property",
        "bytes",
        "bytearray",
        "complex",
        "divmod",
        "bin",
        "hex",
        "oct",
        "ord",
        "chr",
        "ascii",
        "repr",
        "eval",
        "exec",
        "compile",
        "globals",
        "locals",
        "memoryview",
        "frozenset",
    }
)

# Pure constant namespaces (shape.triangleup, size.small, location.abovebar, …)
_ENUM_NS = frozenset(
    {
        "location",
        "shape",
        "size",
        "position",
        "display",
        "xloc",
        "yloc",
        "extend",
        "scale",
        "format",
        "order",
        "text",
        "font",
        "session",
    }
)

_STYLE_NS = frozenset(
    {
        "label",
        "plot",
        "line",
        "box",
        "table",
        "hline",
        "polyline",
    }
)

# Bare linestyle / plot style tokens used as identifiers (v3-v4 style)
_LINESTYLE_NAMES = frozenset(
    {
        "solid",
        "dotted",
        "dashed",
        "line",
        "arrowup",
        "arrowdown",
        "circles",
        "cross",
        "linebr",
        "area",
        "columns",
        "histogram",
        "stepline",
        "steplinebr",
    }
)

# Method-style TA: ``expr.rma(p)`` / ``(x).sma(14)`` → ``ta.rma(expr, p)``
_METHOD_TA = frozenset(
    {
        "sma",
        "ema",
        "rma",
        "wma",
        "vwma",
        "rsi",
        "stdev",
        "stoch",
        "cci",
        "atr",
        "change",
        "roc",
        "mom",
        "highest",
        "lowest",
        "highestbars",
        "lowestbars",
        "cum",
        "sum",
        "dev",
        "variance",
        "linreg",
        "percentrank",
        "barssince",
        "rising",
        "falling",
        "alma",
        "hma",
        "tsi",
        "obv",
        "vwap",
        "tr",
        "correlation",
        "kama",
        "cmf",
        "stochrsi",
        "willr",
        "fixnan",
        "nz",
    }
)


# Method form: arr.push(x) / m.put(k,v) / t.cell(...) → array_push / map_put / table_cell
_ARRAY_METHODS: dict[str, str] = {
    "push": "array_push",
    "pop": "array_pop",
    "shift": "array_shift",
    "unshift": "array_unshift",
    "get": "array_get",
    "set": "array_set",
    "remove": "array_remove",
    "clear": "array_clear",
    "size": "array_size",
    "fill": "array_fill",
    "includes": "array_includes",
    "join": "array_join",
    "sort": "array_sort",
    "sort_indices": "array_sort_indices",
    "reverse": "array_reverse",
    "slice": "array_slice",
    "copy": "array_copy",
    "concat": "array_concat",
    "indexof": "array_indexof",
    "lastindexof": "array_lastindexof",
    "binary_search": "array_binary_search",
    "binary_search_leftmost": "array_binary_search_leftmost",
    "binary_search_rightmost": "array_binary_search_rightmost",
    "insert": "array_insert",
    "first": "array_first",
    "last": "array_last",
    "avg": "array_avg",
    "min": "array_min",
    "max": "array_max",
    "sum": "array_sum",
    "stdev": "array_stdev",
    "variance": "array_variance",
    "median": "array_median",
    "covariance": "array_covariance",
    "mode": "array_mode",
    "standardize": "array_standardize",
    "normalized": "array_normalized",
    "abs": "array_abs",
    "every": "array_every",
    "some": "array_some",
    "percentile_linear_interpolation": "array_percentile_linear_interpolation",
    "percentile_nearest_rank": "array_percentile_nearest_rank",
    "percentrank": "array_percentrank",
    # matrix methods (same surface as array for avg/max/…; extra matrix-only below)
    "row": "matrix_row",
    "col": "matrix_col",
    "submatrix": "matrix_submatrix",
    "add_col": "matrix_add_col",
    "add_column": "matrix_add_col",
    "remove_col": "matrix_remove_col",
    "remove_column": "matrix_remove_col",
    "add_row": "matrix_add_row",
    "remove_row": "matrix_remove_row",
    "reshape": "matrix_reshape",
    "swap_rows": "matrix_swap_rows",
    "swap_columns": "matrix_swap_columns",
    # NOTE: matrix.sort/reverse share method names with array; array wins in this
    # flat map. Type-aware dispatch would map m.sort → matrix_sort (tracked separately).
    "eigenvalues": "matrix_eigenvalues",
    "eigenvectors": "matrix_eigenvectors",
    "rank": "matrix_rank",
    "trace": "matrix_trace",
    "rows": "matrix_rows",
    "columns": "matrix_columns",
    "det": "matrix_det",
    "inv": "matrix_inv",
    "pinv": "matrix_pinv",
    "transpose": "matrix_transpose",
    "mult": "matrix_mult",
    "diff": "matrix_diff",
    "kron": "matrix_kron",
    "pow": "matrix_pow",
    "elements_count": "matrix_elements_count",
    "is_square": "matrix_is_square",
}
# matrix.* / method attrs that yield a list-of-lists (or array) handle, not a float.
_MATRIX_HANDLE_ATTRS = frozenset(
    {
        "row",
        "col",
        "submatrix",
        "remove_row",
        "remove_col",
        "remove_column",
        "copy",
        "kron",
        "concat",
        "transpose",
        "inv",
        "pinv",
        "mult",
        "diff",
        "pow",
        "eigenvalues",
        "eigenvectors",
        "reshape",
    }
)
_MAP_METHODS: dict[str, str] = {
    "put": "map_put",
    "get": "map_get",
    "remove": "map_remove",
    "clear": "map_clear",
    "contains": "map_contains",
    "keys": "map_keys",
    "values": "map_values",
    "size": "map_size",
    "copy": "map_copy",
    "put_all": "map_put_all",
}
_TABLE_METHODS: dict[str, str] = {
    "cell": "table_cell",
    "cell_set": "table_cell_set",
    "clear": "table_clear",
    "delete": "table_delete",
    "merge_cells": "table_merge_cells",
}
# Bare library-style verbs (no receiver) — avoid sum/min/max/size/clear clashes
_BARE_COLLECTION: dict[str, str] = {
    "push": "array_push",
    "pop": "array_pop",
    "shift": "array_shift",
    "unshift": "array_unshift",
    "includes": "array_includes",
    "indexof": "array_indexof",
    "lastindexof": "array_lastindexof",
    "concat": "array_concat",
    "put": "map_put",
    "cell": "table_cell",
}

# Receiver type ids whose ``obj.method()`` form is a host builtin
# (``label.set_xy``), not a user ``method`` of the same name.
_DRAWING_TYPE_NS = {
    "label": "label",
    "line": "line",
    "box": "box",
    "table": "table",
    "polyline": "polyline",
    "linefill": "linefill",
}

_DRAWING_FUNCS = frozenset(
    {
        "hline",
        "bgcolor",
        "barcolor",
        "fill",
        "plotshape",
        "plotchar",
        "plotarrow",
        "plotbar",
        "plotcandle",
        "label_new",
        "line_new",
        "box_new",
        "table_new",
        "polyline_new",
        "linefill_new",
        "line_fill",
        "label_delete",
        "line_delete",
        "box_delete",
        "table_delete",
        "polyline_delete",
    }
)


class CompilerVisitor(NodeVisitor):
    """Lower a Pine :class:`~pynescript.ast.node.Script` AST to executable Python.

    Responsibilities
    ----------------
    - Walk statements/expressions and emit bar-loop body lines + nested UDFs.
    - Track series buffers (``*_arr``), plots, UDT/map/string series, strategy.
    - Flip :attr:`object_mode` when features are incompatible with nopython.
    - Emit either :meth:`_emit_numeric_mode` or :meth:`_emit_object_mode` from
      :meth:`visit_Script`.

    Parameters
    ----------
    force_object_mode:
        Engine recovery when nopython JIT cannot type the generated body
        (pyobject arrays / unicode ops). AST walk is identical; only the final
        emit path is pinned to object mode (strips ``@numba.njit`` from UDFs).

    Key attributes (filled during visit)
    ------------------------------------
    ``plots``:
        Ordered ``{"title": ...}`` entries used by the host for tuple→dict packing.
    ``object_mode`` / ``force_object_mode``:
        Backend selection flags.
    ``functions``:
        Pre-rendered UDF source strings (module scope above the bar loop).
    ``func_*`` maps:
        UDF metadata for call-site packing (series params/locals, free series/
        scalars, chart/strategy/drawings context) — see :meth:`visit_FunctionDef`
        and :meth:`_emit_user_func_call`.
    """

    def __init__(self, *, force_object_mode: bool = False, libraries: list[dict] | None = None):
        super().__init__()
        self.arrays: set[str] = set()
        # Host-supplied per-bar columns read by the script (``aggressor_side``,
        # ``bid``, ``ask``). They become extra execute_script_compiled params,
        # not allocated locals. Sorted at emit time for a stable signature.
        self.host_columns: set[str] = set()
        self.host_column_names: tuple[str, ...] = ()
        # Temp series for history on a call/expression (``ta.lowest(x, n)[k]``).
        self._hist_expr_n = 0
        self.plots: list[dict] = []
        # Pine ident → last plot()/hline() title (`u = plot(high)` → fill(u, l)).
        self._plot_var_titles: dict[str, str] = {}
        self.functions: list[str] = []
        self.in_function = False
        self.local_vars: set[str] = set()
        # Pine names known numeric in the current function (nz classifier).
        self.numeric_locals: set[str] = set()
        # Object-mode state
        # force_object_mode: engine recovery when nopython JIT cannot type the
        # generated body (pyobject arrays / unicode ops). Still walks AST the
        # same way; only the final emit path is pinned to object mode.
        self.force_object_mode = bool(force_object_mode)
        self.object_mode = bool(force_object_mode)
        # Library sources supplied by the host; exported free functions are
        # inlined into the generated module (alias, Pine name) -> py def name.
        self.libraries = list(libraries or [])
        self.library_methods: dict[tuple[str, str], str] = {}
        # Exported library UDTs: (alias, Pine type) -> registered type name.
        # Types keep their Pine name (methods dispatch by receiver type), so a
        # same-named script type is a hard collision (fail closed).
        self.library_types: dict[tuple[str, str], str] = {}
        # Exported types outside the scalar-field slice: (alias, type) -> reason.
        self.library_types_skipped: dict[tuple[str, str], str] = {}
        self.library_type_names: set[str] = set()
        # UDT-receiver methods outside the slice: Pine name -> reason.
        self.library_skipped_methods: dict[str, str] = {}
        # Emitted library methods whose receiver is a UDT (receiver-type guard).
        self.library_udt_methods: set[str] = set()
        self._registering_library_type = False
        # Cross-library inlining: active import chain (cycle guard) and
        # (namespace, name, version) -> synthetic alias already emitted.
        self._library_import_stack: list[tuple[str, str, int]] = []
        self._library_inlined: dict[tuple[str, str, int], str] = {}
        self._xlib_alias_i = 0
        self.library_inline_error: str | None = None
        # True only while resolving plot/fill/hline arguments: literal colors
        # there are metadata for numeric synthesis. Elsewhere (bgcolor,
        # drawings, assignments) keep the legacy object-mode helper path.
        self._fold_literal_color = False
        self.uses_strategy = False
        self.uses_alerts = False
        self.strategy_kwargs: dict[str, str] = {}
        # Name → const-like Python expr for strategy() ctor kwargs (literals / input defvals).
        # reference requires const for most strategy() params; pyne compile mirrors that by folding
        # bar-constant series (``lev = input.float(10)`` → ``leverage=10``) into the broker ctor.
        self.const_like_values: dict[str, str] = {}
        self.udt_types: dict[str, list[str]] = {}  # type name -> field names
        # type name -> field name -> emitted default expr (``false`` → ``False``)
        self.udt_field_defaults: dict[str, dict[str, str]] = {}
        self.udt_vars: set[str] = set()  # series names holding UDT instances
        # var / param name → UDT type id (method overload dispatch by receiver)
        self.udt_var_types: dict[str, str] = {}
        # type name → field name → field type id (``StatsData.wins`` → ``SideStats``)
        self.udt_field_types: dict[str, dict[str, str]] = {}
        # type name → field names whose default is an unknown library call. The
        # field holds an interpret ``_StubLib``; ``size``/``length``/``len`` on
        # it (or any member chain rooted there) is 0, not na.
        self.udt_stub_fields: dict[str, set[str]] = {}
        self.map_vars: set[str] = set()  # var map names (single object, not series)
        self.scalar_vars: set[str] = set()  # non-series locals (map handles, etc.)
        # ``once`` fired flags (Aug 2026). Script-level bools stay nopython;
        # a ``once`` inside a UDF forces object mode + module-level flags.
        self.once_flags: list[str] = []
        self.once_in_function: bool = False
        # ``varip`` names: re-init when ``__isrealtime`` (object-mode tick loop).
        self.varip_vars: set[str] = set()
        self.user_funcs: set[str] = set()  # user-defined function names (Pine ids)
        # Top-level UDF names hoisted before the body walk so a script-level
        # input/variable that shares a name with a *later* UDF still renames its
        # store to ``name__loc`` (``maType = input.string(...)`` + ``maType(...)``
        # def). Kept separate from :attr:`user_funcs` so overload detection in
        # :meth:`visit_FunctionDef` is unaffected.
        self._pre_func_names: set[str] = set()
        # Pine UDF name → safe Python def name (``from`` → ``from_``)
        self.func_name_map: dict[str, str] = {}
        self.series_params: set[str] = set()  # UDF params used as series (history)
        self.series_locals: set[str] = set()  # UDF locals used with history (current fn)
        self.param_names: set[str] = set()  # current UDF formal parameter names
        self.loop_counters: set[str] = set()  # active for-loop counter names (scalars)
        # ForTo is emitted as ``while``; ``continue`` must still increment.
        self._loop_inc_stack: list[str] = []
        # Assign/reassign of a for/while expression writes the last body value here.
        self._loop_result_target: str | None = None
        # enum Name → {member: AST value or None}
        self.enum_types: dict[str, dict[str, object]] = {}
        self.func_series_params: dict[str, set[str]] = {}
        self.func_series_locals: dict[str, list[str]] = {}  # func -> local names needing state arr
        self.func_st_params: dict[str, list[str]] = {}  # func -> transitive __st_* params
        self.func_param_names: dict[str, list[str]] = {}
        self.func_param_defaults: dict[str, dict[str, str]] = {}
        # Same-name UDF/method overloads: Pine id → emitted Python def names (def order)
        self.func_overloads: dict[str, list[str]] = {}
        # Emitted py name → first formal type id (method receiver), if annotated
        self.func_receiver_types: dict[str, str | None] = {}
        # Emitted py name → formal type tags (same-arity float/bool/color dispatch)
        self.func_param_type_tags: dict[str, list[str | None]] = {}
        self.func_free_series: dict[str, list[str]] = {}
        self.func_free_scalars: dict[str, list[str]] = {}
        self.func_returns_sequence: set[str] = set()
        self.func_returns_numeric: set[str] = set()
        # Numeric/mixed tuples (``f() => [1, 2]``): still sequence-marked so
        # ``a = f()`` is a handle, but multi-unpack stays float series.
        self.func_returns_tuple: set[str] = set()
        # Per-element kinds of a tuple return ("udt" / "string" / "seq" / "num").
        # A UDT or string element must not be stored through safe_float.
        self.func_tuple_kinds: dict[str, tuple[str, ...]] = {}
        # Last expr is ``Type.new(...)`` / UDT handle — never float(dict).
        self.func_returns_udt: set[str] = set()
        # UDF name -> UDT type ids it can return. A set lets ambiguous
        # same-name overloads stay uninferred instead of guessing a receiver.
        self.func_return_udt_types: dict[str, set[str]] = {}
        self.local_sequence_vars: set[str] = set()
        self._free_scalars_current: set[str] = set()
        self.func_needs_bar: dict[str, bool] = {}
        self.func_needs_strategy: dict[str, bool] = {}
        self.func_needs_drawings: dict[str, bool] = {}
        self.func_needs_n_bars: dict[str, bool] = {}
        # UDFs that emit ``compile_security_htf_value(..., data_feed=…, data_provider=…)``
        # need those execute_script_compiled locals passed as trailing params, since
        # UDFs are module-scope and cannot close over the bar-loop frame.
        self.func_needs_data_feed: dict[str, bool] = {}
        self.string_series: set[str] = set()  # per-bar string/color series (object dtype)
        # Bar-constant string/color scalars (input.string, color.red, …). Distinct from
        # scalar_vars which also holds numeric intermediates and drawing/array handles.
        self.string_scalars: set[str] = set()
        self.import_aliases: set[str] = set()  # library import aliases (ae, activation, …)
        # Names assigned from an unknown ``alias.ctor(...)`` call: interpret models
        # the result as a chainable empty-collection stub (``_StubLib``); the
        # compiler tracks them so ``x.field.size()`` lowers to 0, not na.
        self.library_stub_vars: set[str] = set()
        self._expr_cum_i: int = 0  # synthetic state arrays for cum(expr)
        self._expr_src_i: int = 0  # synthetic series for non-array TA sources
        self._ta_state_i: int = 0  # synthetic fixed-size state for incremental TA
        # ``ticker.heikinashi`` / ``request.security(…HA…)`` → fill ha_*_arr each bar
        self.needs_heikinashi: bool = False
        # ``time_close`` / ``time_close[n]`` → next-bar open (last + 86400000)
        self.needs_time_close: bool = False
        # Fixed-size state vectors: (name, length) allocated once outside bar loop
        self.fixed_state: list[tuple[str, int]] = []
        # name → size for cloning UDF call-site state (Pine: each call is independent)
        self._fixed_state_size: dict[str, int] = {}
        self._udf_call_site_i: int = 0  # unique suffix for per-call-site state clones
        self._current_func_name: str | None = None  # active UDF for __st_* src arrays
        # Pine name → safe Python identifier within current UDF scope
        self.ident_map: dict[str, str] = {}
        # When True, visit_If emits `return` on tail expressions (UDF result if-expr)
        self.if_return_mode: bool = False
        # True while lowering a statement-form ``Expr`` (not an assigned Call).
        # Statement ``hline`` / ``fill`` can stay nopython (series + meta only).
        self._stmt_expr: bool = False
        # Statement-form hline/fill to inject into object-mode body (mixed scripts).
        self._hline_fill_events: list[tuple[str, list[str], dict[str, str]]] = []
        # Top-level assigned hline targets whose handle is never referenced:
        # safe to synthesize metadata + plot series and stay numeric.
        self._unused_hline_targets: set[str] = set()
        # Interpret capture index (plot/hline/fill/bgcolor/plotshape/plotchar).
        # Empty ``plot(..., title="")`` keys use ``plot_{index}`` so they match
        # Runtime packaging even when drawings are not in ``self.plots``.
        self._visual_plot_i: int = 0

    @staticmethod
    def _is_simple_default_expr(expr: str) -> bool:
        """True if expr is safe to put as a Python default (literal-ish)."""
        e = expr.strip()
        if e in ("True", "False", "None", "np.nan"):
            return True
        if len(e) >= 2 and e[0] in ("'", '"') and e[-1] == e[0]:
            return True
        try:
            float(e)
            return True
        except ValueError:
            return False

    def _alloc_fixed_state(self, prefix: str, size: int) -> str:
        """Allocate a small float state vector for amortized-O(1) TA kernels."""
        name = f"__{prefix}{self._ta_state_i}_st"
        self._ta_state_i += 1
        self.fixed_state.append((name, size))
        self._fixed_state_size[name] = size
        return name

    @staticmethod
    def _is_ta_state_buf(name: str) -> bool:
        """True for incremental TA fixed buffers (``__sma0_st``) or clones."""
        if not name.startswith("__") or not name:
            return False
        # Templates: __ema0_st; call-site clones: __ema0_st_c3, __st_f_x_c1
        if name.endswith("_st"):
            return True
        if re.search(r"_st_c\d+$", name):
            return True
        return False

    @staticmethod
    def _is_series_local_state(name: str) -> bool:
        """True for UDF series-local history arrays (``__st_fn_local``)."""
        return name.startswith("__st_")

    def _series_local_template_is_object(self, name: str) -> bool:
        """True when ``__st_{func}_{local}`` (or a ``_cN`` clone) needs object dtype.

        Call-site clones of chart.point / array / drawing series locals must not
        land in float64 buffers (``ValueError: setting an array element with a
        sequence`` when storing pivot lists or point dicts).
        """
        if not name.startswith("__st_"):
            return False
        base = re.sub(r"(_c\d+)+$", "", name)
        obj_sl = getattr(self, "object_series_locals", set())
        if not obj_sl:
            return False
        for func_name, slocs in getattr(self, "func_series_locals", {}).items():
            for s in slocs:
                if s in obj_sl and base == f"__st_{func_name}_{s}":
                    return True
        return False

    def _clone_state_arg_for_call(self, name: str) -> str:
        """Allocate an independent state buffer for one UDF call site.

        Pine gives each call of a function its own series execution context. The
        visitor previously passed the same ``__smaN_st`` / ``__st_fn_x`` buffers
        to every call of a UDF, so multi-length MA helpers (ribbon / KST / PPO)
        corrupted each other within a bar.
        """
        cs = self._udf_call_site_i
        clone = f"{name}_c{cs}"
        if self._is_ta_state_buf(name) and not self._is_series_local_state(name):
            size = self._fixed_state_size.get(name)
            if size is None:
                for n, s in self.fixed_state:
                    if n == name:
                        size = s
                        break
            if size is None:
                # Nested clone of a prior call-site buffer — inherit size via prefix
                base = re.sub(r"(_c\d+)+$", "", name)
                size = self._fixed_state_size.get(base, 8)
            self.fixed_state.append((clone, size))
            self._fixed_state_size[clone] = size
            return clone
        # Series-local history (full bar arrays) or unknown __st_* form
        self.arrays.add(clone)
        if self._series_local_template_is_object(name):
            if not hasattr(self, "object_state_bufs"):
                self.object_state_bufs = set()
            self.object_state_bufs.add(clone)
        return clone

    @staticmethod
    def _try_nonneg_int_const(expr: str) -> int | None:
        """Parse a non-negative integer literal from an emitted expr, else None."""
        e = (expr or "").strip()
        if re.fullmatch(r"\d+", e):
            return int(e)
        return None

    @staticmethod
    def _safe_ident(name: str) -> str:
        """Avoid shadowing Python builtins/keywords used in generated code."""
        if not name:
            return name
        if name in _PY_RESERVED or keyword.iskeyword(name):
            return f"{name}_"
        return name

    # Chart OHLCV parameter array bases — user series with these names must not
    # clobber ``vol_arr`` / ``close_arr`` / … (e.g. ``string vol = "|HiVol"``).
    _CHART_ARR_BASES = frozenset({"open", "high", "low", "close", "vol"})

    # numba builtins that return a *tuple* (multi-return). A single-target store
    # (``macdValue = ta.macd(...)``) must not treat the raw call as a float64
    # scalar — it is lowered via ``safe_float`` (first element) unless the expr
    # is explicitly indexed ``(...)``[k]``. Keep in sync with ``known_multi`` in
    # :meth:`_visit_tuple_assign`.
    _TUPLE_NUMBA_CALLS = frozenset(
        {
            "numba_bb",
            "numba_bb_inc",
            "numba_kc",
            "numba_kc_inc",
            "numba_macd",
            "numba_macd_inc",
            "numba_dmi",
            "numba_dmi_inc",
            "numba_supertrend",
            "numba_supertrend_inc",
            "numba_stochrsi",
            "numba_stochrsi_inc",
            "numba_aroon",
            "numba_aroon_up_down",
            "numba_vwap_bands_inc",
        }
    )

    # Pine names that would rebind generated-module imports (``import numpy as np``)
    # or collide with the ``na`` → ``np.nan`` builtin if assigned as locals.
    _MODULE_SHADOW_IDENTS = frozenset({"np", "na"})

    # ``barstate.*`` flags are bar-loop locals. Module-scope UDFs cannot close
    # over them, so a UDF that reads ``barstate.isrealtime`` / ``isconfirmed``
    # / ``ishistory`` / ``isnew`` must receive them as trailing context params
    # (same plumbing as the chart OHLCV arrays and ``__bar_idx``).
    _BARSTATE_CTX = ("__isrealtime", "__ishistory", "__isnew", "__isconfirmed")

    def _series_arr_name(self, name: str) -> str:
        """Python array identifier for a user series (mangles chart collisions)."""
        if name in self._CHART_ARR_BASES:
            return f"__user_{name}_arr"
        return f"{name}_arr"

    def _series_local_arr(self, name: str) -> str:
        """UDF series-local buffer name. Never reuses chart ``vol_arr`` / OHLCV.

        A Pine local ``var vol`` must not consume the chart volume formal
        ``vol_arr`` (def/call arity mismatch; ``volume[length]`` would also
        read the local). Same for ``open`` / ``high`` / ``low`` / ``close``.
        """
        if name in self._CHART_ARR_BASES:
            return self._series_arr_name(name)
        py = self._py_ident(name)
        if py in self._CHART_ARR_BASES:
            return self._series_arr_name(py)
        return f"{py}_arr"

    def _is_object_dtype_arr(self, arr: str) -> bool:
        """True when ``arr`` is a string/color or UDT object series buffer."""
        # Call-site clones of object UDF series locals (no ``_arr`` suffix)
        if arr in getattr(self, "object_state_bufs", set()):
            return True
        if self._series_local_template_is_object(arr):
            return True
        if not arr.endswith("_arr"):
            return False
        base = arr[: -len("_arr")]
        if base.startswith("__user_"):
            base = base[len("__user_") :]
        obj_sl = getattr(self, "object_series_locals", set())
        return base in self.udt_vars or base in self.string_series or base in obj_sl

    def _protect_module_shadow(self, name: str) -> str:
        """Rename Pine names that would rebind generated ``np`` (numpy) or ``na``.

        Tuple unpack / assign of ``np`` (e.g. ``[…, np, dp] = zg.czigzag(...)``)
        must not emit ``np = …`` inside the bar loop — that makes every later
        ``np.nan`` / ``np.full`` an UnboundLocalError.
        """
        if name in self._MODULE_SHADOW_IDENTS:
            mapped = f"{name}__loc"
            self.ident_map[name] = mapped
            return mapped
        return name

    def _py_ident(self, name: str) -> str:
        """Resolve a Pine local/param name to the emitted Python identifier."""
        if name in self._MODULE_SHADOW_IDENTS:
            return self._protect_module_shadow(name)
        if name in self.ident_map:
            return self.ident_map[name]
        safe = self._safe_ident(name)
        if safe != name:
            self.ident_map[name] = safe
        return safe

    def _dmi_as_scalar(self, val: str) -> str:
        """``ta.dmi`` returns ``(+DI, -DI, ADX)``; a scalar store keeps ADX."""
        if not val:
            return val
        s = val.strip()
        if re.search(r"\bnumba_dmi(?:_inc)?\s*\(", s) and not s.endswith("]"):
            return f"({s})[2]"
        return val

    @staticmethod
    def _resolve_args(
        args: list[str],
        kwargs: dict[str, str],
        names: tuple[str, ...],
        *,
        aliases: dict[str, str] | None = None,
    ) -> list[str]:
        """Merge positional + keyword args into Pine parameter order.

        Keyword-only calls like ``array.get(id=x, index=0)`` otherwise leave
        ``args`` empty and crash on ``args[0]``.
        """
        aliases = aliases or {}
        out: list[str] = []
        for i, name in enumerate(names):
            if i < len(args):
                out.append(args[i])
                continue
            if name in kwargs:
                out.append(kwargs[name])
                continue
            # common aliases (initial_value → fill, etc.)
            found = False
            for alt, canon in aliases.items():
                if canon == name and alt in kwargs:
                    out.append(kwargs[alt])
                    found = True
                    break
            if not found:
                break
        return out

    @staticmethod
    def _strip_bar_idx(expr: str) -> str:
        """Strip only a trailing ``[__bar_idx]`` from a pure series ref."""
        suffix = "[__bar_idx]"
        if expr.endswith(suffix):
            return expr[: -len(suffix)]
        return expr

    def _is_series_arr_expr(self, expr: str) -> bool:
        """True when expr is a pure series array ref (optionally bar-indexed).

        Must be a bare identifier (``foo_arr`` / ``close_arr[__bar_idx]``), never a
        compound such as ``(clv) * vol_arr[__bar_idx]`` — those end in ``_arr`` after
        stripping the index and would be wrongly passed to numba TA as the source.
        """
        a = self._strip_bar_idx(expr)
        if a in (
            "open_arr",
            "high_arr",
            "low_arr",
            "close_arr",
            "vol_arr",
        ):
            return True
        # Pure user/synthetic series arrays only (no ops / parens / spaces).
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*_arr", a):
            return True
        if expr.endswith("[__bar_idx]") and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", a):
            return True
        return False

    def _materialize_series_source(self, expr: str) -> str:
        """Ensure a TA source is a full series array for numba_* history.

        Pure array refs pass through. Compounds (numba_abs(...), close*2) are
        written into a synthetic series via numba_store_src.
        Object mode uses store_src_py so list/str handles never do ``list + 0.0``.

        Object-dtype series (string/UDT) must never be passed to njit TA kernels
        (``array(pyobject)`` TypingError) — re-materialize as float64 via
        ``store_src_py``.
        """
        if self._is_series_arr_expr(expr):
            base = self._strip_bar_idx(expr)
            if self._is_object_dtype_arr(base):
                # Rebuild a float64 synthetic series from object cells.
                if self.in_function and self._current_func_name:
                    sid = f"__st_{self._current_func_name}__src{self._expr_src_i}"
                else:
                    sid = f"__src{self._expr_src_i}_arr"
                self._expr_src_i += 1
                self.arrays.add(sid)
                self.object_mode = True
                return f"store_src_py({sid}, {base}[__bar_idx], __bar_idx)"
            return base
        if self.in_function and self._current_func_name:
            sid = f"__st_{self._current_func_name}__src{self._expr_src_i}"
        else:
            sid = f"__src{self._expr_src_i}_arr"
        self._expr_src_i += 1
        self.arrays.add(sid)
        # Loop counters alone are numeric scalars — do not force object materialize.
        _obj_scalars = self.scalar_vars - self.loop_counters
        if self.object_mode or self.string_series or self.udt_vars or _obj_scalars:
            # Coerce non-numeric (list/str handles) via safe_float — avoids
            # ``(list) + 0.0`` TypeError when Pine arrays feed TA sources.
            return f"store_src_py({sid}, {expr}, __bar_idx)"
        return f"numba_store_src({sid}, ({expr}) + 0.0, __bar_idx)"

    # ------------------------------------------------------------------ script
    def visit_Import(self, node: ast.Import):
        """Reject recursive library imports, then inline the library body."""
        key = (str(node.namespace or ""), str(node.name or ""), int(node.version or 1))
        if key in self._library_import_stack:
            self.library_inline_error = (
                f"recursive library import {key[0]}/{key[1]}/{key[2]} is not supported; use mode=interpret or auto"
            )
            return ""
        incoming_alias = str(node.alias or node.name or "")
        if incoming_alias in self._library_inlined.values() and key not in self._library_inlined:
            # A consumer alias equal to one of our synthetic aliases would
            # hijack another library's calls; fail closed instead.
            self.library_inline_error = (
                f"import alias {incoming_alias} collides with an internal library alias; use mode=interpret or auto"
            )
            return ""
        self._library_import_stack.append(key)
        try:
            return self._visit_import_inner(node)
        finally:
            self._library_import_stack.pop()

    def _next_xlib_alias(self, exclude: set[str] | None = None) -> str:
        """Return a synthetic import alias no existing or local alias uses."""
        exclude = exclude or set()
        while True:
            self._xlib_alias_i += 1
            alias = f"__xlib_{self._xlib_alias_i}"
            if (
                alias not in self.import_aliases
                and alias not in self._library_inlined.values()
                and alias not in exclude
            ):
                return alias

    def _visit_import_inner(self, node: ast.Import):
        """Track the alias and inline exported free functions from library source."""
        alias = node.alias or node.name
        if alias:
            self.import_aliases.add(alias)
            # Module-scope scalar so free-var plumbing can pass np.nan (Pine na)
            self.scalar_vars.add(alias)
        self.object_mode = True
        if not self.libraries:
            return ""
        lib = next(
            (
                item
                for item in self.libraries
                if str(item.get("namespace") or "") == str(node.namespace or "")
                and str(item.get("name") or "") == str(node.name or "")
                and int(item.get("version") or 1) == int(node.version or 1)
            ),
            None,
        )
        if lib is None:
            self.library_inline_error = f"library source not supplied for {node.namespace}/{node.name}/{node.version}; use mode=interpret or auto"
            return ""
        try:
            from pynescript.ast.helper import parse as _parse_pine

            # parse() caches trees by source hash; never rename/strip export on
            # the cached instance or a second consumer sees a mutated library.
            lib_tree = copy.deepcopy(_parse_pine(str(lib.get("source") or ""), mode="exec"))
        except Exception as exc:
            self.library_inline_error = f"library parse failed: {exc}; use mode=interpret or auto"
            return ""
        exported = [
            stmt
            for stmt in getattr(lib_tree, "body", []) or []
            if type(stmt).__name__ == "FunctionDef" and getattr(stmt, "export", None)
        ]
        exported_types = [
            stmt
            for stmt in getattr(lib_tree, "body", []) or []
            if type(stmt).__name__ == "TypeDef" and getattr(stmt, "export", None)
        ]
        if not exported and not exported_types:
            self.library_inline_error = f"library imports are not supported: {node.namespace}/{node.name} has no exported functions or types; use mode=interpret or auto"
            return ""
        # Resolve this library's own imports first: cross-library calls are
        # rewritten to a synthetic alias that cannot collide with the consumer's
        # or with this library's local aliases. Rewriting happens once, from a
        # local-alias -> synthetic map, so a later mapping can never re-rewrite
        # an earlier synthetic (the sequential-rewrite collision).
        imports = [stmt for stmt in getattr(lib_tree, "body", []) or [] if type(stmt).__name__ == "Import"]
        local_aliases = {str(stmt.alias or stmt.name or "") for stmt in imports}
        cross_namespaces: set[str] = set()
        alias_map: dict[str, str] = {}
        for stmt in imports:
            local_alias = str(stmt.alias or stmt.name or "")
            target_key = (
                str(stmt.namespace or ""),
                str(stmt.name or ""),
                int(stmt.version or 1),
            )
            synthetic = self._library_inlined.get(target_key)
            if synthetic is None:
                synthetic = self._next_xlib_alias(local_aliases)
                stmt.alias = synthetic
                self.visit_Import(stmt)
                if self.library_inline_error:
                    return ""
                self._library_inlined[target_key] = synthetic
            cross_namespaces.add(synthetic)
            if local_alias and local_alias != synthetic:
                alias_map[local_alias] = synthetic
        if alias_map:
            self._rewrite_cross_library_aliases(lib_tree, alias_map)
        # Types first: constructors and method receivers below need them.
        scalar_receivers = {"float", "int", "bool", "color", "string"}
        for td in exported_types:
            pine_type = str(td.name)
            if pine_type in self.udt_types:
                self.library_inline_error = (
                    f"library type {pine_type} collides with another type of the same name; use mode=interpret or auto"
                )
                return ""
            reason = self._library_type_unsupported(td)
            if reason:
                # Keep the alias mapping so a constructor call fails closed with
                # this reason instead of falling through to silent na.
                self.library_types_skipped[(str(alias), pine_type)] = reason
                continue
            self._registering_library_type = True
            try:
                self.visit_TypeDef(td)
            finally:
                self._registering_library_type = False
            self.library_types[(str(alias), pine_type)] = pine_type
            self.library_type_names.add(pine_type)
        seen: set[str] = set()
        skipped: set[str] = set()
        accepted: set[str] = set()
        # Same-library internal calls: every non-method FunctionDef is a
        # potential callee. Duplicate names are ambiguous (the old dict silently
        # kept the last one and miscompiled calls), so fail closed eagerly —
        # matching the exported-overload guard. Only the closure reachable from
        # an inlined export is validated/emitted, so unused helpers stay inert.
        local_funcs: dict[str, Any] = {}
        for stmt in getattr(lib_tree, "body", []) or []:
            if type(stmt).__name__ != "FunctionDef" or getattr(stmt, "method", 0):
                continue
            local_name = str(stmt.name)
            if local_name in local_funcs:
                self.library_inline_error = (
                    f"overloaded library method/function {local_name} is not supported; use mode=interpret or auto"
                )
                return ""
            local_funcs[local_name] = stmt
        emitted_nodes: set[int] = set()
        emitted_names: dict[int, str] = {}
        emitted_by_name: dict[str, str] = {}
        # emit_local renames shared AST nodes; keep the Pine names for the loop.
        exported_names = {id(stmt): str(stmt.name) for stmt in exported}

        def emit_local(name: str, stack: tuple[str, ...]) -> str:
            """Emit a same-library callee (callees first); empty string on error."""
            if name in stack:
                self.library_inline_error = (
                    f"recursive library function {name} is not supported; use mode=interpret or auto"
                )
                return ""
            target = local_funcs.get(name)
            if target is None:
                return ""
            if id(target) in emitted_nodes:
                return emitted_names[id(target)]
            emitted_name = self._safe_ident(f"__lib_{alias}_{name}")
            for callee in self._library_called_names(target):
                if callee in local_funcs and not emit_local(callee, (*stack, name)):
                    return ""
            params = {arg.name for arg in getattr(target, "args", []) or [] if hasattr(arg, "name")}
            unsupported = self._library_function_unsupported(target, params, set(local_funcs), cross_namespaces)
            if unsupported:
                self.library_inline_error = f"library function {name} {unsupported}; use mode=interpret or auto"
                return ""
            self._rewrite_library_calls(target, emitted_by_name)
            target.name = emitted_name
            target.export = None
            self.visit_FunctionDef(target)
            emitted_nodes.add(id(target))
            emitted_names[id(target)] = emitted_name
            emitted_by_name[name] = emitted_name
            return emitted_name

        for fn in exported:
            is_udt_method = False
            if getattr(fn, "method", 0):
                if str(fn.name) in local_funcs:
                    # A local free helper and an exported method share the
                    # mangled name; fail closed instead of letting one win.
                    self.library_inline_error = (
                        f"overloaded library method/function {fn.name} is not supported; use mode=interpret or auto"
                    )
                    return ""
                recv = self._type_spec_name(getattr(fn.args[0], "type", None)) if getattr(fn, "args", None) else None
                if recv not in scalar_receivers and recv not in self.library_type_names:
                    # Receiver is neither a scalar nor an inlined library type.
                    # Track the name so a same-name scalar method cannot silently
                    # win the overload, and so instance calls fail closed.
                    skipped.add(fn.name)
                    self.library_skipped_methods[str(fn.name)] = (
                        f"receiver type {recv or 'unknown'} is not an inlined library type"
                    )
                    continue
                is_udt_method = recv not in scalar_receivers
            pine_name = exported_names[id(fn)]
            if id(fn) in emitted_nodes and not getattr(fn, "method", 0):
                # This exact node was already emitted as a callee of an earlier
                # export; expose it instead of emitting a second copy. Identity,
                # not name: a different same-name node is an overload (above).
                seen.add(pine_name)
                accepted.add(pine_name)
                self.library_methods[(str(alias), str(pine_name))] = emitted_names[id(fn)]
                continue
            if pine_name in seen or pine_name in skipped:
                self.library_inline_error = (
                    f"overloaded library method/function {pine_name} is not supported; use mode=interpret or auto"
                )
                return ""
            seen.add(pine_name)
            accepted.add(pine_name)
            params = {arg.name for arg in getattr(fn, "args", []) or [] if hasattr(arg, "name")}
            unsupported = self._library_function_unsupported(fn, params, set(local_funcs), cross_namespaces)
            if unsupported:
                self.library_inline_error = f"library function {pine_name} {unsupported}; use mode=interpret or auto"
                return ""
            # Reachable same-library callees are emitted before this body; the
            # seed stack catches self-recursion on the entry point.
            for callee in self._library_called_names(fn):
                if callee in local_funcs and not emit_local(callee, (str(pine_name),)):
                    return ""
            self._rewrite_library_calls(fn, emitted_by_name)
            if is_udt_method:
                # Keep the Pine name: ``instance.method()`` dispatches through
                # func_receiver_types / udt_var_types, so a mangled name would
                # never be found from the call site.
                emitted = self._safe_ident(pine_name)
                self.library_udt_methods.add(emitted)
            else:
                emitted = self._safe_ident(f"__lib_{alias}_{pine_name}")
                fn.name = emitted
                emitted_by_name[str(pine_name)] = emitted
                emitted_nodes.add(id(fn))
                emitted_names[id(fn)] = emitted
            fn.export = None
            self.visit_FunctionDef(fn)
            self.library_methods[(str(alias), str(pine_name))] = emitted
        if accepted & skipped:
            name = sorted(accepted & skipped)[0]
            self.library_inline_error = (
                f"overloaded library method/function {name} is not supported; use mode=interpret or auto"
            )
            return ""
        return ""

    def visit_Script(self, node: ast.Script):
        """Root: visit body, allocate any missed ``*_arr``, choose backend emit.

        Forces object mode for string/UDT/map/scalar object handles or when
        :attr:`force_object_mode` is set (engine nopython recovery).
        """
        self._register_enums(node.body)
        self._register_func_names(node.body)
        self._unused_hline_targets = self._collect_unused_hline_targets(node.body)
        body_lines: list[str] = []
        for stmt in node.body:
            val = self.visit(stmt)
            if val:
                body_lines.append(val)

        # Safety net: any ``*_arr`` referenced in body/functions must be allocated
        # (covers reassign-to-drawing discarding arrays, empty strategy stubs, …).
        _chart = {
            "open_arr",
            "high_arr",
            "low_arr",
            "close_arr",
            "vol_arr",
            "time_arr",
            *_HOST_COLUMN_ARRS,
        }
        blob = "\n".join(body_lines) + "\n" + "\n".join(self.functions)
        for m in re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*_arr)\b", blob):
            if m not in _chart and not m.startswith("__st_"):
                self.arrays.add(m)

        # Freeze the host-column list before emitting either backend's signature.
        self.host_column_names = tuple(sorted(self.host_columns))

        # String/color/UDT/map series must never enter njit (non-precise pyobject).
        # Pure numeric loop counters live in scalar_vars only while the for-body
        # is visited (and are discarded after); any residual scalar_vars here are
        # object handles (maps, drawings, string inputs) and force object mode.
        _obj_scalars = self.scalar_vars - self.loop_counters
        if self.string_series or self.udt_vars or self.map_vars or _obj_scalars:
            self.object_mode = True
        if self.force_object_mode:
            self.object_mode = True

        # Numeric nopython is historical-only: it hardcodes barstate flags and
        # has no tick loop, so it cannot honor varip's per-tick persistence.
        # Route any script containing varip through object mode, which owns
        # var/varip rollback. UDF varip already forces object mode; this closes
        # the top-level silent varip-as-var path.
        if self.varip_vars:
            self.object_mode = True

        # Statement hline/fill skipped in-loop drawings to stay nopython.
        # Mixed scripts that later flip object_mode still need those events.
        if self.object_mode and self._hline_fill_events:
            for func_name, args, kwargs in self._hline_fill_events:
                ev = self._emit_drawing(func_name, args, kwargs)
                if ev:
                    body_lines.append(ev)

        if self.object_mode:
            return self._emit_object_mode(body_lines)
        return self._emit_numeric_mode(body_lines)

    def _host_signature_tail(self) -> str:
        """Comma-prefixed host-column params for ``execute_script_compiled``.

        Inserted after ``time_arr`` and before realtime kwargs so positional
        host arrays line up across numeric and object backends.
        """
        return "".join(f", {host_column_array_name(name)}" for name in self.host_column_names)

    def _emit_numeric_mode(self, body_lines: list[str]) -> str:
        """Emit njit bar-loop module; plots returned as a tuple for host packing.

        ``@numba.njit(cache=False)`` — code is exec'd from ``<string>`` so disk
        cache locators do not apply. Star-imports :mod:`numba_builtins`.
        """
        lines = [
            "import numpy as np",
            "import numba",
            "from pynescript.compiler.numba_builtins import *",
            "",
        ]
        for func in self.functions:
            lines.append(func)
            lines.append("")

        lines.extend(
            [
                # cache=False: function is exec'd from <string> (no disk locator)
                "@numba.njit(cache=False)",
                "def execute_script_compiled("
                "open_arr, high_arr, low_arr, close_arr, vol_arr, time_arr"
                f"{self._host_signature_tail()}):",
                "    n_bars = len(close_arr)",
            ]
        )
        self._emit_time_close_init(lines, indent="    ")
        for arr in sorted(self.arrays):
            if arr == "time_close_arr":
                continue
            lines.append(f"    {arr} = np.full(n_bars, np.nan)")
        self._emit_series_local_state(lines, indent="    ")
        self._emit_fixed_state(lines, indent="    ")
        self._emit_once_flags(lines, indent="    ")
        self._emit_barstate_flag_inits(lines, indent="    ")
        for idx in range(len(self.plots)):
            lines.append(f"    plot_{idx} = np.full(n_bars, np.nan)")
        lines.append("    for __bar_idx in range(n_bars):")
        if self.needs_heikinashi:
            for hl in self._heikinashi_bar_update_lines():
                lines.append(f"        {hl}")
        if not body_lines:
            lines.append("        pass")
        for raw_line in body_lines:
            line = raw_line.replace("\n", "\n        ")
            lines.append(f"        {line}")

        # Tuple return avoids Numba typed.Dict construction/iteration overhead.
        if self.plots:
            plots_tuple = ", ".join(f"plot_{i}" for i in range(len(self.plots)))
            if len(self.plots) == 1:
                plots_tuple += ","
            lines.append(f"    return ({plots_tuple})")
        else:
            lines.append("    return ()")
        return "\n".join(lines)

    def _emit_object_mode(self, body_lines: list[str]) -> str:
        """Python bar loop with UDT dicts, maps, drawing, and strategy events."""
        lines = [
            "import numpy as np",
            "from pynescript.compiler.numba_builtins import *",
            "from pynescript.util.datafeed import poll_forming_ohlcv",
            "",
        ]
        if self.uses_strategy:
            lines.append("from pynescript.compiler.strategy_broker import CompileStrategyBroker")
            lines.append("from pynescript.compiler.strategy_broker import StrategyOrderError")
            lines.append("")
        if self.uses_alerts:
            lines.append("from pynescript.ast.evaluator.builtins.alerts import AlertEvent")
            lines.append("from pynescript.ast.evaluator.builtins.alerts import FREQ_ALL")
            lines.append("from pynescript.ast.evaluator.builtins.alerts import FREQ_ONCE_PER_BAR_CLOSE")
            lines.append("from pynescript.ast.evaluator.builtins.alerts import normalize_alert_freq")
            lines.append("")
        self._emit_once_module_globals(lines)
        for func in self.functions:
            # strip @numba.njit for object-mode user functions
            cleaned = "\n".join(l for l in func.splitlines() if not l.startswith("@numba"))
            lines.append(cleaned)
            lines.append("")
        # Module-scope alert state: UDFs are module-scope too and cannot close
        # over execute_script_compiled locals, so __emit_alert (and the __alerts
        # / __alert_fire_bars state it mutates) live here at module level. The
        # state is always initialized because the result dict always references
        # __alerts; the __emit_alert helper itself is only emitted when alerts
        # are used.
        lines.extend(["__alerts = []", "__alert_fire_bars = {}", ""])
        if self.uses_alerts:
            lines.extend(
                [
                    "def __emit_alert(message, freq='once_per_bar', title=None, source='alert', bar_idx=0, time_ms=None, confirmed=True):",
                    "    freq_n = normalize_alert_freq(freq)",
                    "    if freq_n == FREQ_ONCE_PER_BAR_CLOSE and not confirmed:",
                    "        return",
                    "    try:",
                    "        bar_index = int(bar_idx)",
                    "    except (TypeError, ValueError):",
                    "        bar_index = None",
                    "    if freq_n != FREQ_ALL and bar_index is not None:",
                    "        key = (str(source or 'alert'), str(title or ''), str('' if message is None else message), freq_n)",
                    "        last = __alert_fire_bars.get(key)",
                    "        if last is not None and last == bar_index:",
                    "            return",
                    "        __alert_fire_bars[key] = bar_index",
                    "    try:",
                    "        time_val = int(time_ms) if time_ms is not None and time_ms == time_ms else None",
                    "    except (TypeError, ValueError):",
                    "        time_val = None",
                    "    title_s = None if title is None else str(title)",
                    "    __alerts.append(AlertEvent(message='' if message is None else str(message), freq=freq_n, bar_index=bar_index, time=time_val, title=title_s, source=str(source or 'alert')).to_dict())",
                    "",
                ]
            )

        lines.extend(
            [
                "def execute_script_compiled("
                "open_arr, high_arr, low_arr, close_arr, vol_arr, time_arr"
                f"{self._host_signature_tail()}"
                ", rt_first=None, rt_ticks=1, data_feed=None, feed_symbol='', data_provider=None):",
                "    n_bars = len(close_arr)",
                "    open_arr = np.asarray(open_arr, dtype=np.float64)",
                "    high_arr = np.asarray(high_arr, dtype=np.float64)",
                "    low_arr = np.asarray(low_arr, dtype=np.float64)",
                "    close_arr = np.asarray(close_arr, dtype=np.float64)",
                "    vol_arr = np.asarray(vol_arr, dtype=np.float64)",
                "    time_arr = np.asarray(time_arr, dtype=np.float64)",
                "    if data_feed is not None:",
                "        open_arr = np.array(open_arr, dtype=np.float64, copy=True)",
                "        high_arr = np.array(high_arr, dtype=np.float64, copy=True)",
                "        low_arr = np.array(low_arr, dtype=np.float64, copy=True)",
                "        close_arr = np.array(close_arr, dtype=np.float64, copy=True)",
                "        vol_arr = np.array(vol_arr, dtype=np.float64, copy=True)",
                "        time_arr = np.array(time_arr, dtype=np.float64, copy=True)",
                "    __drawings = []",
                # Per-run reset for module-level alert state. __alerts /
                # __alert_fire_bars live at module scope (UDFs and __emit_alert
                # cannot see execute_script_compiled locals), so a cached
                # CompiledScript would otherwise accumulate alerts and carry
                # stale once-per-bar gates across runs. Rebind fresh objects
                # every call; mirrors _emit_once_flags for module-level once flags.
                "    global __alerts, __alert_fire_bars",
                "    __alerts = []",
                "    __alert_fire_bars = {}",
            ]
        )
        if self.uses_alerts:
            self._emit_object_alert_helpers(lines)
        self._emit_time_close_init(lines, indent="    ")
        if self.uses_strategy:
            # Broker ctor kwargs from strategy() declaration when present.
            # Only const-like exprs (literals or folded input/const series) — never
            # ``name_arr[__bar_idx]`` (undefined at ctor time; not a reference const either).
            sk = self.strategy_kwargs
            ctor_args = []
            for key in (
                "initial_capital",
                "commission_value",
                "commission_type",
                "slippage",
                "mintick",
                "pyramiding",
                "avg_price_model",
                "default_qty_type",
                "default_qty_value",
                "leverage",
                "margin_long",
                "margin_short",
            ):
                if key not in sk:
                    continue
                resolved = self._resolve_strategy_ctor_kwarg(sk[key])
                if resolved is None:
                    continue
                py_key = "slippage_ticks" if key == "slippage" else key
                ctor_args.append(f"{py_key}={resolved}")
            ctor = ", ".join(ctor_args)
            lines.append(f"    __strategy = CompileStrategyBroker({ctor})")
            # End-of-bar history for strategy.position_size[n] (always when broker)
            self.arrays.add("__strategy_position_size_arr")
            self.arrays.add("__strategy_position_avg_price_arr")
            self.arrays.add("__strategy_closed_trades_arr")
        for arr in sorted(self.arrays):
            # Never reallocate chart OHLCV parameters (user `vol` string series is
            # mangled to __user_vol_arr via _series_arr_name).
            if arr in (
                "open_arr",
                "high_arr",
                "low_arr",
                "close_arr",
                "vol_arr",
                "time_arr",
                "time_close_arr",
                *_HOST_COLUMN_ARRS,
            ):
                continue
            # object series use object dtype
            if self._is_object_dtype_arr(arr):
                lines.append(f"    {arr} = np.empty(n_bars, dtype=object)")
            else:
                lines.append(f"    {arr} = np.full(n_bars, np.nan)")
        self._emit_series_local_state(lines, indent="    ")
        self._emit_fixed_state(lines, indent="    ")
        self._emit_once_flags(lines, indent="    ")
        for name in sorted(self.map_vars | self.scalar_vars):
            # Import aliases used as values (and later ``float(alias)`` / plot)
            # must be Pine na, never Python None.
            if name in self.import_aliases:
                lines.append(f"    {name} = np.nan")
            else:
                lines.append(f"    {name} = None")
        for idx in range(len(self.plots)):
            lines.append(f"    plot_{idx} = np.full(n_bars, np.nan)")
        self._emit_object_realtime_prelude(lines, indent="    ")
        self._emit_object_mode_bar_loop(lines, body_lines)

        # Use repr so titles with apostrophes (Spearman's Rho) stay valid Python.
        dict_items = [f"{p['title']!r}: plot_{i}" for i, p in enumerate(self.plots)]
        extras = ["'__drawings': __drawings", "'__alerts': __alerts"]
        if self.uses_strategy:
            extras.append("'__events': __strategy.to_events()")
            extras.append("'__position_size': __strategy.position_size")
            extras.append("'__netprofit': __strategy.netprofit")
            extras.append("'__equity': __strategy.equity")
        ret_parts = dict_items + extras
        lines.append("    return {" + ", ".join(ret_parts) + "}")
        return "\n".join(lines)

    def _emit_object_alert_helpers(self, lines: list[str]) -> None:
        """Nested object-mode helpers: frequency-gated ``AlertEvent`` append."""
        lines.extend(
            [
                "    def __alert_truthy(cond):",
                "        if cond is None:",
                "            return False",
                "        try:",
                "            if cond != cond:",
                "                return False",
                "        except Exception:",
                "            pass",
                "        try:",
                "            return bool(cond)",
                "        except Exception:",
                "            return False",
            ]
        )

    def _emit_alert_call(self, func_name: str, args: list[str], kwargs: dict[str, str]) -> str:
        """Lower ``alert()`` / ``alertcondition()``; force object mode."""
        self.object_mode = True
        self.uses_alerts = True
        # ``__isconfirmed`` is a bar-loop local (seeded by
        # ``_emit_barstate_flag_inits`` and updated per realtime tick) and a
        # trailing context param for UDFs (``_BARSTATE_CTX``). Reference it
        # directly: the generated module is exec'd with a restricted
        # ``__builtins__`` that has no ``locals``, so the old defensive
        # ``locals().get("__isconfirmed", True)`` raised ``NameError``.
        loc = "__bar_idx, time_arr[__bar_idx], __isconfirmed"
        if func_name == "alert":
            message = kwargs.get("message")
            if message is None:
                message = args[0] if args else None
            if message is None:
                return ""
            freq = kwargs.get("freq")
            if freq is None:
                freq = args[1] if len(args) > 1 else repr("once_per_bar")
            return f"__emit_alert({message}, {freq}, None, 'alert', {loc})"
        cond = kwargs.get("condition")
        if cond is None:
            cond = args[0] if args else "False"
        title = kwargs.get("title")
        if title is None:
            title = args[1] if len(args) > 1 else repr("Alert")
        message = kwargs.get("message")
        if message is None:
            message = args[2] if len(args) > 2 else repr("Alert")
        fire = f"__emit_alert({message}, 'once_per_bar', {title}, 'alertcondition', {loc})"
        return f"({fire} if __alert_truthy({cond}) else None)"

    def _emit_series_local_state(self, lines: list[str], *, indent: str = "    ") -> None:
        """Preallocate persistent arrays for UDF series locals (history across bars)."""
        obj_sl = getattr(self, "object_series_locals", set())
        for func_name, slocs in sorted(self.func_series_locals.items()):
            for s in slocs:
                # Drawing/UDT/string/var-object series locals need object dtype
                if s in self.udt_vars or s in self.string_series or s in obj_sl:
                    lines.append(f"{indent}__st_{func_name}_{s} = np.empty(n_bars, dtype=object)")
                else:
                    lines.append(f"{indent}__st_{func_name}_{s} = np.full(n_bars, np.nan)")

    def _emit_fixed_state(self, lines: list[str], *, indent: str = "    ") -> None:
        """Preallocate small state vectors for incremental TA kernels."""
        for name, size in self.fixed_state:
            lines.append(f"{indent}{name} = np.full({size}, np.nan)")

    def _alloc_once_flag(self) -> str:
        """Unique ``__once_fired_N`` name; UDF-scoped ``once`` forces object mode."""
        name = f"__once_fired_{len(self.once_flags)}"
        self.once_flags.append(name)
        if self.in_function:
            self.once_in_function = True
            self.object_mode = True
        return name

    def _emit_once_module_globals(self, lines: list[str]) -> None:
        """Module-level flags so object-mode UDFs can mutate them."""
        if not self.once_in_function:
            return
        for name in self.once_flags:
            lines.append(f"{name} = False")
        if self.once_flags:
            lines.append("")

    def _emit_once_flags(self, lines: list[str], *, indent: str = "    ") -> None:
        """Initialize ``once`` flags before the bar loop (reset each run)."""
        if not self.once_flags:
            return
        if self.once_in_function:
            for name in self.once_flags:
                lines.append(f"{indent}global {name}")
                lines.append(f"{indent}{name} = False")
            return
        for name in self.once_flags:
            lines.append(f"{indent}{name} = False")

    def _emit_barstate_flag_inits(self, lines: list[str], *, indent: str = "    ") -> None:
        """Historical barstate defaults (numeric loop never updates these)."""
        lines.append(f"{indent}__isrealtime = False")
        lines.append(f"{indent}__isconfirmed = True")
        lines.append(f"{indent}__ishistory = True")
        lines.append(f"{indent}__isnew = True")

    def _var_init_buf(self, name: str) -> str:
        """Length-1 slot, nan until this ``var`` declaration executes once.

        Script-level buffers live in ``fixed_state`` (realtime rollback already
        copies that list). A UDF buffer is named so the free-series scan passes
        it through and each call site gets its own clone.
        """
        if self.in_function:
            func = getattr(self, "_current_func_name", None) or "fn"
            buf = f"__vinit_{self._safe_ident(str(func))}_{self._safe_ident(name)}_st"
        else:
            buf = f"__vinit_{self._safe_ident(name)}_st"
        if buf not in self._fixed_state_size:
            self.fixed_state.append((buf, 1))
            self._fixed_state_size[buf] = 1
        return buf

    def _var_init_cond(self, is_varip: bool, name: str | None = None) -> str:
        """First execution of a ``var``; bar 0 or realtime for ``varip``.

        ``var`` used to be ``__bar_idx == 0``, so a declaration first reached
        on a later bar stored ``na``. ``varip`` is unchanged.
        """
        if is_varip:
            return "(__bar_idx == 0 or __isrealtime)"
        if not name:
            return "(__bar_idx == 0)"
        return f"var_init_fresh({self._var_init_buf(name)})"

    def _rt_snap_scalars(self) -> list[str]:
        """Python locals rolled back on unconfirmed realtime ticks (not varip)."""
        names = (self.scalar_vars | self.map_vars) - self.varip_vars
        return [n for n in sorted(names) if n.isidentifier()]

    def _emit_object_realtime_prelude(self, lines: list[str], *, indent: str = "    ") -> None:
        """Normalize ``rt_first`` / ``rt_ticks`` and seed barstate flags."""
        self._emit_barstate_flag_inits(lines, indent=indent)
        lines.append(f"{indent}try:")
        lines.append(f"{indent}    __rt_ticks = int(rt_ticks)")
        lines.append(f"{indent}except (TypeError, ValueError):")
        lines.append(f"{indent}    __rt_ticks = 1")
        lines.append(f"{indent}if __rt_ticks < 1:")
        lines.append(f"{indent}    __rt_ticks = 1")
        lines.append(f"{indent}if rt_first is None:")
        lines.append(f"{indent}    __rt_first = n_bars")
        lines.append(f"{indent}else:")
        lines.append(f"{indent}    try:")
        lines.append(f"{indent}        __rt_first = int(rt_first)")
        lines.append(f"{indent}    except (TypeError, ValueError):")
        lines.append(f"{indent}        __rt_first = 0")
        lines.append(f"{indent}    if __rt_first < 0:")
        lines.append(f"{indent}        __rt_first = 0")

    def _emit_rt_tick_snapshot(self, lines: list[str], *, indent: str) -> None:
        """Snapshot var/once/TA before an unconfirmed realtime tick (varip skipped)."""
        scalars = self._rt_snap_scalars()
        lines.append(f"{indent}__rt_snap_ndraw = len(__drawings)")
        for name in scalars:
            lines.append(f"{indent}__rt_snap_{name} = {name}")
            lines.append(f"{indent}if isinstance({name}, list):")
            lines.append(
                f"{indent}    __rt_snap_{name}_c = "
                f"[__r.copy() if isinstance(__r, (list, dict)) else __r for __r in {name}]"
            )
            lines.append(f"{indent}elif isinstance({name}, dict):")
            lines.append(
                f"{indent}    __rt_snap_{name}_c = "
                f"{{__k: (__v.copy() if isinstance(__v, (list, dict)) else __v) "
                f"for __k, __v in {name}.items()}}"
            )
            lines.append(f"{indent}else:")
            lines.append(f"{indent}    __rt_snap_{name}_c = None")
        for flag in self.once_flags:
            lines.append(f"{indent}__rt_snap_{flag} = {flag}")
        for st_name, _size in self.fixed_state:
            lines.append(f"{indent}__rt_snap_{st_name} = {st_name}.copy()")

    def _emit_rt_tick_restore(self, lines: list[str], *, indent: str) -> None:
        """Restore var/once/TA after an unconfirmed realtime tick (varip persists)."""
        lines.append(f"{indent}del __drawings[__rt_snap_ndraw:]")
        for name in self._rt_snap_scalars():
            lines.append(f"{indent}{name} = __rt_snap_{name}")
            lines.append(f"{indent}if __rt_snap_{name}_c is not None:")
            lines.append(f"{indent}    if isinstance({name}, list):")
            lines.append(f"{indent}        {name}[:] = __rt_snap_{name}_c")
            lines.append(f"{indent}    elif isinstance({name}, dict):")
            lines.append(f"{indent}        {name}.clear()")
            lines.append(f"{indent}        {name}.update(__rt_snap_{name}_c)")
        for flag in self.once_flags:
            lines.append(f"{indent}{flag} = __rt_snap_{flag}")
        for st_name, _size in self.fixed_state:
            lines.append(f"{indent}{st_name}[:] = __rt_snap_{st_name}")

    def _emit_object_mode_bar_loop(self, lines: list[str], body_lines: list[str]) -> None:
        """Object-mode bar loop with optional realtime multi-tick re-visits."""
        lines.append("    for __bar_idx in range(n_bars):")
        if self.needs_heikinashi:
            for hl in self._heikinashi_bar_update_lines():
                lines.append(f"        {hl}")
        if self.uses_strategy:
            # One-call bar setup + pending fill (same order as Runtime:
            # process pending → evaluate body). Broker uses _mark for market fills.
            lines.append(
                "        __strategy.begin_bar("
                "__bar_idx, "
                "open_arr[__bar_idx], high_arr[__bar_idx], "
                "low_arr[__bar_idx], close_arr[__bar_idx], "
                "int(time_arr[__bar_idx]) if time_arr[__bar_idx] == time_arr[__bar_idx] else 0)"
            )
        lines.append("        __bar_rt = __bar_idx >= __rt_first")
        lines.append("        __n_ticks = __rt_ticks if __bar_rt else 1")
        lines.append("        for __tick_i in range(__n_ticks):")
        lines.append("            __isrealtime = __bar_rt")
        lines.append("            __ishistory = (not __bar_rt)")
        lines.append("            __isnew = (not __bar_rt) or (__tick_i == 0)")
        lines.append("            __isconfirmed = (not __bar_rt) or (__tick_i == __n_ticks - 1)")
        lines.append("            if __bar_rt and data_feed is not None:")
        lines.append("                __polled = poll_forming_ohlcv(data_feed, feed_symbol)")
        lines.append("                if __polled is not None:")
        lines.append("                    time_arr[__bar_idx] = __polled[0]")
        lines.append("                    open_arr[__bar_idx] = __polled[1]")
        lines.append("                    high_arr[__bar_idx] = __polled[2]")
        lines.append("                    low_arr[__bar_idx] = __polled[3]")
        lines.append("                    close_arr[__bar_idx] = __polled[4]")
        lines.append("                    vol_arr[__bar_idx] = __polled[5]")
        if self.uses_strategy:
            lines.append("            if __bar_rt:")
            lines.append("                __strategy.ratchet_trails(high_arr[__bar_idx], low_arr[__bar_idx])")
            lines.append(
                "                __strategy.update_open_trade_extremes(high_arr[__bar_idx], low_arr[__bar_idx])"
            )
        lines.append("            if __bar_rt and __tick_i < __n_ticks - 1:")
        if self.uses_strategy:
            lines.append("                __st_snap = __strategy.snapshot()")
        self._emit_rt_tick_snapshot(lines, indent="                ")
        if self.uses_strategy:
            # Intra-bar tick path (interpret parity): pending limit/stop orders
            # from earlier bars are re-evaluated against each polled forming
            # bar *after* the per-tick broker snapshot, so unconfirmed fills
            # roll back and the confirmed tick commits. Errors become
            # StrategyOrderError → host ERROR_KIND_ORDER.
            lines.append("            if __bar_rt and __n_ticks > 1 and __strategy.pending_orders:")
            lines.append("                try:")
            lines.append("                    __strategy.process_pending_orders(")
            lines.append("                        open_arr[__bar_idx], high_arr[__bar_idx],")
            lines.append("                        low_arr[__bar_idx], close_arr[__bar_idx],")
            lines.append("                    )")
            lines.append("                except StrategyOrderError:")
            lines.append("                    raise")
            lines.append("                except Exception as __order_exc:")
            lines.append("                    raise StrategyOrderError(str(__order_exc)) from __order_exc")
            lines.append("                __strategy.update_open_trade_extremes(")
            lines.append("                    high_arr[__bar_idx], low_arr[__bar_idx]")
            lines.append("                )")
        if not body_lines and not self.uses_strategy:
            lines.append("            pass")
        for raw_line in body_lines:
            line = raw_line.replace("\n", "\n            ")
            lines.append(f"            {line}")
        if not body_lines and self.uses_strategy:
            lines.append("            pass")
        lines.append("            if __bar_rt and __tick_i < __n_ticks - 1:")
        if self.uses_strategy:
            lines.append("                __strategy.restore(__st_snap)")
            lines.append("                __strategy.ratchet_trails(high_arr[__bar_idx], low_arr[__bar_idx])")
            lines.append(
                "                __strategy.update_open_trade_extremes(high_arr[__bar_idx], low_arr[__bar_idx])"
            )
        self._emit_rt_tick_restore(lines, indent="                ")
        if self.uses_strategy:
            lines.append("        __strategy_position_size_arr[__bar_idx] = float(__strategy.position_size)")
            lines.append("        __strategy_position_avg_price_arr[__bar_idx] = float(__strategy.position_avg_price)")
            lines.append("        __strategy_closed_trades_arr[__bar_idx] = float(__strategy.closed_trades)")

    # ---------------------------------------------------------------- statements
    def visit_TypeDef(self, node: ast.TypeDef):
        """Register UDT field names and defaults; forces object mode. No runtime emit."""
        if not self._registering_library_type and node.name in self.library_type_names:
            # Library types keep their Pine name (no mangling), so a script type
            # of the same name would silently merge two different layouts.
            self.library_inline_error = (
                f"script type {node.name} collides with an imported library type; use mode=interpret or auto"
            )
            return ""
        self.object_mode = True
        fields: list[str] = []
        defaults: dict[str, str] = {}
        field_types: dict[str, str] = {}
        stub_fields: set[str] = set()
        for stmt in node.body:
            if isinstance(stmt, ast.Assign) and isinstance(stmt.target, ast.Name):
                fields.append(stmt.target.id)
                val = getattr(stmt, "value", None)
                if val is not None:
                    defaults[stmt.target.id] = self.visit(val)
                    if self._is_unknown_library_call(val):
                        stub_fields.add(stmt.target.id)
                tn = self._type_spec_name(getattr(stmt, "type", None))
                if tn:
                    field_types[stmt.target.id] = tn
        self.udt_types[node.name] = fields
        self.udt_field_defaults[node.name] = defaults
        if field_types:
            self.udt_field_types[node.name] = field_types
        if stub_fields:
            self.udt_stub_fields[node.name] = stub_fields
        return ""  # type definitions are compile-time only

    def visit_EnumDef(self, node: ast.EnumDef):
        """Enums lower as string/int constants in object mode only.

        Members are registered in :meth:`_register_enums` (script hoisting) so
        ``Dir d = Dir.Up`` works when the enum is declared later.
        """
        self.object_mode = True
        self._register_one_enum(node)
        return ""

    def _register_enums(self, stmts) -> None:
        """Hoist ``enum`` members so forward refs (``Dir.Up`` before the def) work."""
        for stmt in stmts or []:
            if isinstance(stmt, ast.EnumDef):
                self._register_one_enum(stmt)

    def _register_one_enum(self, node: ast.EnumDef) -> None:
        name = getattr(node, "name", None)
        if not name:
            return
        members: dict[str, object] = dict(self.enum_types.get(name) or {})
        for item in node.body or []:
            target = getattr(item, "target", None)
            if isinstance(target, ast.Name):
                members[target.id] = getattr(item, "value", None)
        self.enum_types[name] = members

    def _register_func_names(self, stmts) -> None:
        """Hoist top-level UDF names so an earlier input sharing the name renames.

        ``maType = input.string(...)`` (line 83) precedes ``maType(src, ...) =>``
        (line 286). Without a forward declaration the assign never sees the name
        in ``user_funcs`` and the module scalar rebinds the Python def, making
        every ``maType(...)`` call raise ``'str' object is not callable``.
        """
        for stmt in stmts or []:
            if isinstance(stmt, ast.FunctionDef) and not getattr(stmt, "method", 0):
                nm = getattr(stmt, "name", None)
                if nm:
                    self._pre_func_names.add(nm)

    def _call_returns_sequence(self, node) -> bool:
        """True when *node* is a Call to a UDF known to return array/list handles."""
        if not isinstance(node, ast.Call):
            return False
        f = node.func
        if isinstance(f, ast.Specialize):
            f = f.value
        if isinstance(f, ast.Name) and f.id in self.func_returns_sequence:
            return True
        if isinstance(f, ast.Attribute) and f.attr in self.func_returns_sequence:
            return True
        return self._is_array_or_matrix_handle(node) or self._is_sequence_producing_call(node)

    def _ast_expr_is_sequence(self, ret_expr) -> bool:
        """True when an AST return/value expression yields an array/list handle.

        Numeric multi-return tuples like ``[alpha, beta]`` are *not* sequences —
        only tuples that contain array handles / sequence locals.
        """
        if ret_expr is None:
            return False
        if isinstance(ret_expr, ast.Tuple):
            return any(self._ast_expr_is_sequence(elt) for elt in ret_expr.elts)
        if isinstance(ret_expr, ast.Name) and ret_expr.id in self.local_sequence_vars:
            return True
        if self._is_array_or_matrix_handle(ret_expr) or self._is_sequence_producing_call(ret_expr):
            return True
        if isinstance(ret_expr, ast.Call) and self._call_returns_sequence(ret_expr):
            return True
        return False

    def _return_expr_is_sequence(self, expr: str) -> bool:
        """Classify a generated ``return <expr>`` as array/list vs numeric."""
        if not expr:
            return False
        e = expr.strip()
        # List construction / array-ish literals in generated code
        if e.startswith("["):
            return True
        if "[np.nan]" in e or ("[]" in e and ("*" in e or "list(" in e)):
            return True
        if ".copy(" in e or ".extend(" in e:
            return True
        # Bare name → sequence local?
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", e):
            pine = e
            for k, v in self.ident_map.items():
                if v == e:
                    pine = k
                    break
            return pine in self.local_sequence_vars or e in self.local_sequence_vars
        # Tuple/list of names or mixed: sequence if any component is a sequence local
        # or contains nested list construction.
        if self.local_sequence_vars and (e.startswith("(") or "," in e):
            for sv in self.local_sequence_vars:
                py = self.ident_map.get(sv, sv)
                if re.search(rf"\b{re.escape(py)}\b", e) or re.search(rf"\b{re.escape(sv)}\b", e):
                    return True
        if self._looks_like_sequence_expr(e):
            # Pure ``(a, b)`` name-tuples of non-sequence locals are numeric multi-return
            if re.fullmatch(
                r"\(\s*[A-Za-z_][A-Za-z0-9_]*(\s*,\s*[A-Za-z_][A-Za-z0-9_]*)*\s*,?\s*\)",
                e,
            ):
                return False
            return True
        return False

    def _rhs_is_sequence(self, node, val: str | None = None) -> bool:
        """True when RHS is/list-like and must not be stored into float64 series."""
        if self._is_array_or_matrix_handle(node) or self._is_sequence_producing_call(node):
            return True
        if self._call_returns_sequence(node):
            return True
        if isinstance(node, ast.Tuple):
            # Whole-tuple assign to one name (rare) → keep as sequence/object.
            # Multi-target unpack goes through ``_visit_tuple_assign`` instead.
            return True
        if isinstance(node, ast.Name) and node.id in self.local_sequence_vars:
            return True
        if isinstance(node, ast.Name) and node.id in self.scalar_vars:
            # Re-bind of an existing array handle scalar (still a sequence at runtime
            # only if it was one — keep non-sequence scalars numeric via other paths).
            pass
        if val is not None and self._looks_like_sequence_expr(val):
            return True
        # UDF call text still looks like ``knn(...)`` — catch even if AST name missed
        if isinstance(val, str) and val:
            for uf in self.func_returns_sequence:
                if re.search(rf"\b{re.escape(uf)}\s*\(", val):
                    return True
        return False

    def _func_body_returns_string(self, body_lines: list[str]) -> bool:
        """True when UDF return expressions look like string/size/color literals.

        Switch/if-expr bodies often land as a bare ternary *before* the
        trailing ``return`` is prepended — so also inspect the last body line
        even without a ``return`` prefix.
        """
        if not body_lines:
            return False
        candidates: list[str] = []
        for line in body_lines:
            for raw in str(line).split("\n"):
                stripped = raw.strip()
                if stripped.startswith("return "):
                    candidates.append(stripped[len("return ") :].strip())
        # Last physical line of the last body chunk (switch → ternary)
        last_chunk = str(body_lines[-1]).split("\n")[-1].strip()
        if last_chunk.startswith("return "):
            candidates.append(last_chunk[len("return ") :].strip())
        else:
            candidates.append(last_chunk)
        if any(self._looks_like_string_expr(c) for c in candidates if c):
            return True
        # ``min_tick_format() => format`` after ``format = "#.#"``
        str_ids = set(self.string_scalars) | set(self.string_series)
        str_ids |= {self.ident_map.get(s, s) for s in str_ids}
        for cand in candidates:
            ident = cand
            if ident.startswith("return "):
                ident = ident[len("return ") :].strip()
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", ident):
                pine = ident
                for k, v in self.ident_map.items():
                    if v == ident:
                        pine = k
                        break
                if pine in str_ids or ident in str_ids:
                    return True
        return False

    def _call_returns_string(self, node) -> bool:
        """True when Call targets a known string-returning UDF."""
        if not isinstance(node, ast.Call):
            return False
        f = node.func
        if isinstance(f, ast.Specialize):
            f = f.value
        name = None
        if isinstance(f, ast.Name):
            name = f.id
        elif isinstance(f, ast.Attribute):
            name = f.attr
        if name and name in getattr(self, "func_returns_string", set()):
            return True
        # Same-arity color/string overload: ``negate(chart.bg_color)`` is not float.
        # Only a *genuine* multi-impl overload set qualifies — a single UDF whose
        # first param merely selects by string (``ma(maType, src, len)``) still
        # returns a float, so a lone impl must not trip the string branch.
        if name and name in getattr(self, "func_overloads", {}):
            _ovs = self.func_overloads.get(name) or []
            if len(_ovs) > 1:
                args = list(getattr(node, "args", None) or [])
                first = None
                if args:
                    a0 = args[0]
                    if hasattr(a0, "value") and getattr(a0, "name", None) is None:
                        first = a0.value
                    elif hasattr(a0, "name") and a0.name:
                        first = a0.value
                    else:
                        first = a0
                inf = self._infer_udf_arg_type(first)
                if inf in ("color", "string"):
                    return True
        return False

    def _func_last_value_expr(self, last_ast):
        """AST expression a UDF actually returns (last Expr / Assign RHS)."""
        if isinstance(last_ast, ast.Expr):
            return last_ast.value
        if isinstance(last_ast, (ast.Assign, ast.ReAssign)):
            return last_ast.value
        return None

    def _tuple_elem_kind(self, expr) -> str:
        """Kind of one tuple-return element: udt, string, seq, or num."""
        if expr is None:
            return "num"
        if isinstance(expr, ast.Tuple) or self._ast_expr_is_sequence(expr):
            return "seq"
        if isinstance(expr, ast.Name):
            if expr.id in self.udt_vars:
                return "udt"
            if expr.id in self.string_series or expr.id in self.string_scalars:
                return "string"
            if expr.id in self.local_sequence_vars:
                return "seq"
            return "num"
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return "string"
        if self._looks_like_udt_ctor(expr) or self._call_returns_udt(expr):
            return "udt"
        if self._is_stringy_value(expr) or self._call_returns_string(expr):
            return "string"
        return "num"

    def _func_body_returns_udt(self, last_ast) -> bool:
        """True when the UDF result is a UDT instance (``Type.new(...)`` / handle)."""
        ret_expr = self._func_last_value_expr(last_ast)
        if self._looks_like_udt_ctor(ret_expr) or self._looks_like_udt_copy(ret_expr):
            return True
        if isinstance(ret_expr, ast.Name) and ret_expr.id in self.udt_vars:
            return True
        if isinstance(last_ast, (ast.Assign, ast.ReAssign)):
            t = last_ast.target
            if isinstance(t, ast.Name) and t.id in self.udt_vars:
                return True
        # Last statement is if/else whose branches return Type.new(...)
        if_node = last_ast
        if isinstance(last_ast, ast.Expr) and isinstance(last_ast.value, ast.If):
            if_node = last_ast.value
        if isinstance(if_node, ast.If):
            return self._if_branches_return_udt(if_node)
        return False

    def _if_branches_return_udt(self, node) -> bool:
        """True when every nonempty if/elif/else tail looks like a UDT ctor."""
        cur = node
        saw = False
        while isinstance(cur, ast.If):
            body = list(cur.body or [])
            if body and self._func_body_returns_udt(body[-1]):
                saw = True
            nxt = cur.orelse
            if len(nxt) == 1 and isinstance(nxt[0], ast.If):
                cur = nxt[0]
                continue
            if nxt and self._func_body_returns_udt(nxt[-1]):
                saw = True
            break
        return saw

    def _call_returns_udt(self, node) -> bool:
        """True when Call targets a UDF known to return a UDT / object handle."""
        if not isinstance(node, ast.Call):
            return False
        f = node.func
        if isinstance(f, ast.Specialize):
            f = f.value
        name = None
        if isinstance(f, ast.Name):
            name = f.id
        elif isinstance(f, ast.Attribute):
            name = f.attr
        if name and name in getattr(self, "func_returns_udt", set()):
            return True
        if name in ("security", "request_security"):
            raw = self._security_expression_node(node)
            if raw is not None and (
                (isinstance(raw, ast.Name) and raw.id in self.udt_vars)
                or self._looks_like_udt_ctor(raw)
                or self._looks_like_udt_copy(raw)
            ):
                return True
        return self._looks_like_udt_ctor(node) or self._looks_like_udt_copy(node)

    def _val_looks_like_udt_dict(self, val: str | None) -> bool:
        """Visited Python expr is a UDT/object dict — never store into float64."""
        if not isinstance(val, str) or not val:
            return False
        s = val.strip()
        if "__type__" in s:
            return True
        if s.startswith("{") and s.endswith("}") and ":" in s:
            return True
        return self._looks_like_object_handle_expr(s)

    def _func_body_returns_sequence(self, node, last_ast, body_lines: list[str]) -> bool:
        """Infer UDF returns a list/array handle or a tuple bound to one name.

        Array handles (``array.new*``, list locals) mark the UDF so callers store
        into scalar/object slots instead of float64 series. A last-expr
        ``ast.Tuple`` (or last Assign of a tuple) is also marked so ``a = f()``
        does not write a Python tuple into a float64 series. Multi-unpack of
        numeric tuples still uses float series via :attr:`func_returns_tuple`.
        """
        ret_expr = None
        if isinstance(last_ast, ast.Expr):
            ret_expr = last_ast.value
        elif isinstance(last_ast, (ast.Assign, ast.ReAssign)):
            t = last_ast.target
            if isinstance(t, ast.Name) and t.id in self.local_sequence_vars:
                return True
            ret_expr = last_ast.value
        if self._ast_expr_is_sequence(ret_expr):
            return True
        if isinstance(ret_expr, ast.Name) and ret_expr.id in getattr(self, "object_series_locals", set()):
            return True
        # ``f() => [1, 2]`` / last ``x = [a, b]``: single-target assign needs a
        # sequence handle. Multi-unpack stays numeric via func_returns_tuple.
        if isinstance(ret_expr, ast.Tuple):
            return True
        # Walk *all* return lines (if/else branches), not only the last statement
        for line in body_lines:
            for raw in str(line).split("\n"):
                stripped = raw.strip()
                if stripped.startswith("return "):
                    expr = stripped[len("return ") :].strip()
                    if self._return_expr_is_sequence(expr):
                        return True
                    continue
                # Trailing expression result (no explicit return) as bare name
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", stripped):
                    pine = stripped
                    for k, v in self.ident_map.items():
                        if v == stripped:
                            pine = k
                            break
                    if pine in self.local_sequence_vars or stripped in self.local_sequence_vars:
                        return True
                if self._return_expr_is_sequence(stripped):
                    return True
        return False

    def _count_name_occurrences(self, node, name: str) -> int:
        """Count every ``Name`` occurrence (assignment target counts as one)."""
        if node is None or not hasattr(node, "_fields"):
            return 0
        total = 1 if isinstance(node, ast.Name) and node.id == name else 0
        for child in _iter_child_values(node):
            if isinstance(child, list):
                for item in child:
                    total += self._count_name_occurrences(item, name)
            else:
                total += self._count_name_occurrences(child, name)
        return total

    def _collect_unused_hline_targets(self, body) -> set[str]:
        """Top-level ``h = hline(...)`` where ``h`` is never referenced again.

        Only a dead handle can be folded to metadata safely; any later read
        (``hline.delete(h)`` / ``fill(h1, h2)`` / ``plot(h)``) keeps object mode.
        """
        out: set[str] = set()
        for stmt in body or []:
            if not isinstance(stmt, ast.Assign):
                continue
            target = getattr(stmt, "target", None)
            value = getattr(stmt, "value", None)
            if not isinstance(target, ast.Name) or not isinstance(value, ast.Call):
                continue
            f = value.func
            if isinstance(f, ast.Specialize):
                f = f.value
            if not (isinstance(f, ast.Name) and f.id == "hline"):
                continue
            # One occurrence == the assignment target itself; no reads/rebinds.
            occurrences = sum(self._count_name_occurrences(stmt, target.id) for stmt in body)
            if occurrences == 1:
                out.add(target.id)
        return out

    def _emit_assigned_hline(self, call: ast.Call, name: str) -> str | None:
        """Synthesize a dead assigned ``hline`` as metadata + numeric series.

        Returns a body snippet (plot write + dead-handle placeholder) when the
        price is proven numeric, else ``None`` and lets the normal object path
        handle it.
        """
        f = call.func
        if isinstance(f, ast.Specialize):
            f = f.value
        if not (isinstance(f, ast.Name) and f.id == "hline"):
            return None
        args: list[str] = []
        kwargs: dict[str, str] = {}
        prev_fold = self._fold_literal_color
        self._fold_literal_color = True
        try:
            for arg in call.args:
                if hasattr(arg, "value"):
                    expr = self.visit(arg.value)
                    if getattr(arg, "name", None):
                        kwargs[str(arg.name)] = expr
                    else:
                        args.append(expr)
                else:
                    args.append(self.visit(arg))
        finally:
            self._fold_literal_color = prev_fold
        price_expr = args[0] if args else "np.nan"
        if not (self._is_safe_numeric_expr(price_expr) or self._is_numeric_or_bool_literal(price_expr)):
            self.object_mode = True
            return None
        title = "hline"
        if "title" in kwargs:
            title = self._literal_str(kwargs["title"], default="hline") or "hline"
        elif len(args) > 1 and args[1]:
            title = self._literal_str(args[1], default="hline") or "hline"
        title = self._unique_plot_title(title)
        entry: dict[str, Any] = {"expr": price_expr, "title": title, "kind": "hline"}
        attrs = self._collect_plot_attrs("hline", args, kwargs)
        if attrs:
            entry["attrs"] = attrs
        self.plots.append(entry)
        self._note_visual_series()
        idx = len(self.plots) - 1
        draw_kwargs = dict(kwargs)
        draw_kwargs["title"] = repr(title)
        self._hline_fill_events.append(("hline", list(args), draw_kwargs))
        return f"plot_{idx}[__bar_idx] = {price_expr}\n{name} = np.nan"

    def _bgcolor_const_color(self, expr: str) -> str | None:
        """Fold a generated color expression to a constant color string."""
        val = self._fold_const(expr)
        if isinstance(val, str) and val.strip():
            return val.strip()
        return None

    def _bgcolor_branch_color(self, node: Any, expr: str) -> tuple[bool, str | None]:
        """Resolve one bgcolor color branch to ``(supported, color)``.

        ``na`` is a supported branch with no color. Every other branch must
        fold to a constant color string; a dynamic color returns
        ``(False, None)`` so the call falls through to object mode instead of
        emitting an all-``na`` series.
        """
        if isinstance(node, ast.Name) and node.id == "na":
            return True, None
        color = self._bgcolor_const_color(expr)
        if color is None:
            return False, None
        return True, color

    def _emit_numeric_bgcolor(self, args: list[str], kwargs: dict[str, str], arg_nodes: list) -> str | None:
        """Synthesize a numeric-condition bgcolor as a 0/1 code series.

        Supported: direct constant color/na, or a ternary color expression with
        a proven-numeric condition and constant/na branches. Dynamic color
        expressions fall through to object mode.
        """
        node = arg_nodes[0] if arg_nodes else None
        if node is None or self.object_mode:
            return None
        true_color: str | None = None
        false_color: str | None = None
        prev_fold = self._fold_literal_color
        self._fold_literal_color = True
        try:
            if isinstance(node, ast.Conditional):
                cond_expr = self.visit(node.test)
                ok_true, true_color = self._bgcolor_branch_color(node.body, self.visit(node.body))
                if not ok_true:
                    return None
                ok_false, false_color = self._bgcolor_branch_color(node.orelse, self.visit(node.orelse))
                if not ok_false:
                    return None
            elif isinstance(node, ast.Name) and node.id == "na":
                cond_expr = "True"
            elif isinstance(node, (ast.Attribute, ast.Call)) or (
                isinstance(node, ast.Constant) and getattr(node, "kind", None) == "#"
            ):
                ok, true_color = self._bgcolor_branch_color(node, args[0] if args else "")
                if not ok:
                    return None
                cond_expr = "True"
            else:
                return None
        finally:
            self._fold_literal_color = prev_fold
        if not (self._is_safe_numeric_expr(cond_expr) or self._is_numeric_or_bool_literal(cond_expr)):
            return None
        title = "bgcolor"
        if "title" in kwargs:
            title = self._literal_str(kwargs["title"], default="bgcolor") or "bgcolor"
        elif len(args) > 1 and self._is_quoted_string_expr(args[1]):
            # Interpret reads a 2nd-positional title only when it is a string
            # and ignores the v5 5th positional (offset/editable/show_last
            # precede title). A numeric offset must never become the title.
            title = self._literal_str(args[1], default="bgcolor") or "bgcolor"
        title = self._unique_plot_title(title)
        attrs = self._collect_plot_attrs("bgcolor", args, kwargs)
        attrs.update({"true_color": true_color, "false_color": false_color})
        entry: dict[str, Any] = {
            "expr": cond_expr,
            "title": title,
            "kind": "bgcolor",
            "attrs": attrs,
        }
        self.plots.append(entry)
        self._note_visual_series()
        idx = len(self.plots) - 1
        draw_kwargs = dict(kwargs)
        draw_kwargs["title"] = repr(title)
        self._hline_fill_events.append(("bgcolor", list(args), draw_kwargs))
        return f"plot_{idx}[__bar_idx] = (1.0 if {cond_expr} else 0.0)"

    @staticmethod
    def _plotshape_arg(
        name: str,
        index: int | None,
        args: list[str],
        kwargs: dict[str, str],
    ) -> str | None:
        """Kwarg-first plotshape arg resolution (``None`` when omitted)."""
        if name in kwargs:
            return kwargs[name]
        if index is not None and len(args) > index:
            return args[index]
        return None

    def _plotshape_const_str(self, expr: str | None) -> tuple[bool, str | None]:
        """Resolve one constant string plotshape attr to ``(supported, value)``.

        ``na`` is supported as an omitted attr; a dynamic expression returns
        ``(False, None)`` so the call falls through to object mode instead of
        emitting metadata that disagrees with interpret.
        """
        if expr is None:
            return True, None
        s = expr.strip()
        if s in ("None", "np.nan"):
            return True, None
        val = self._fold_const(s)
        if isinstance(val, str) and val.strip():
            return True, val.strip()
        return False, None

    def _plotshape_size_value(self, expr: str | None) -> tuple[bool, int | str | None]:
        """Resolve ``size=`` to the integer wire value interpret exports."""
        if expr is None:
            return True, None
        s = expr.strip()
        if s in ("None", "np.nan"):
            return True, None
        val = self._fold_const(s)
        if isinstance(val, bool):
            return False, None
        if isinstance(val, (int, float)):
            return True, int(val)
        if isinstance(val, str) and val in _PLOTSHAPE_SIZE_VALUES:
            return True, _PLOTSHAPE_SIZE_VALUES[val]
        return False, None

    def _emit_numeric_plotshape(self, args: list[str], kwargs: dict[str, str], arg_nodes: list) -> str | None:
        """Synthesize statement-form plotshape as a 1/0 numeric marker series.

        Supported: a proven-numeric condition (including ternary numeric
        expressions and series bools) and constant visual metadata — literal
        title, constant style/location/color/text/size/display, and the
        foldable offset/editable/show_last wire attrs. Dynamic visual metadata
        falls through to object mode; the drawing event is still queued so a
        mixed script that later flips object mode keeps the series key.
        """
        if self.object_mode or self.in_function or not getattr(self, "_stmt_expr", False):
            return None
        cond_expr = self._plotshape_arg("series", 0, args, kwargs)
        if cond_expr is None:
            return None
        cond_expr = cond_expr.strip()
        if cond_expr in ("None", "np.nan"):
            cond_expr = "False"
        if not (self._is_safe_numeric_expr(cond_expr) or self._is_numeric_or_bool_literal(cond_expr)):
            return None

        title_expr = self._plotshape_arg("title", 1, args, kwargs)
        title = "shape"
        if title_expr is not None:
            if not self._is_quoted_string_expr(title_expr):
                return None
            title = self._literal_str(title_expr, default="shape") or "shape"
        title = self._unique_plot_title(title)

        attrs = self._collect_plot_attrs("plotshape", args, kwargs)
        # _collect_plot_attrs silently skips dynamic expressions; the slice
        # must fail closed when a wire attr is present but not constant.
        for name in ("offset", "editable", "show_last"):
            raw = self._plotshape_arg(name, param_index("plotshape", name), args, kwargs)
            if raw is not None and self._fold_const(raw) is None:
                return None

        ok, style = self._plotshape_const_str(self._plotshape_arg("style", 2, args, kwargs))
        if not ok:
            return None
        attrs["style"] = style if style is not None else "shape"

        ok, location = self._plotshape_const_str(self._plotshape_arg("location", 3, args, kwargs))
        if not ok:
            return None
        if location is not None:
            attrs["location"] = location

        ok, color = self._plotshape_const_str(self._plotshape_arg("color", 4, args, kwargs))
        if not ok:
            return None
        if color is not None:
            attrs["color"] = color

        ok, text = self._plotshape_const_str(self._plotshape_arg("text", 6, args, kwargs))
        if not ok:
            return None
        if text is not None:
            attrs["text"] = text

        # Interpret reads only the ``size=`` kwarg (positional text_size is
        # ignored) and exports both size and text_size wire keys.
        ok, size = self._plotshape_size_value(kwargs.get("size"))
        if not ok:
            return None
        if size is not None:
            attrs["size"] = size
            attrs["text_size"] = size

        display_expr = kwargs.get("display")
        if display_expr is not None and display_expr.strip() not in ("None", "np.nan"):
            display_val = self._fold_const(display_expr)
            display = self._coerce_folded_attr("display", display_val) if display_val is not None else None
            if display is None:
                return None
            attrs["display"] = display

        entry: dict[str, Any] = {
            "expr": cond_expr,
            "title": title,
            "kind": "plotshape",
            "attrs": attrs,
        }
        self.plots.append(entry)
        self._note_visual_series()
        idx = len(self.plots) - 1
        draw_kwargs = dict(kwargs)
        draw_kwargs["title"] = repr(title)
        self._hline_fill_events.append(("plotshape", list(args), draw_kwargs))
        return f"numba_store(plot_{idx}, __bar_idx, (1.0 if pine_bool({cond_expr}) else 0.0))"

    def visit_Assign(self, node: ast.Assign):
        # Tuple unpack: [a, b, c] = ta.macd(...) / ta.bb(...)
        if isinstance(node.target, ast.Tuple):
            return self._visit_tuple_assign(node)

        if not isinstance(node.target, ast.Name):
            # field assign obj.field := handled via ReAssign/Attribute
            if isinstance(node.target, ast.Attribute):
                self.object_mode = True
                obj = self.visit(node.target.value)
                val = self.visit(node.value)
                # na-safe: nested UDT field may be nan (motion: this.__timer.offset)
                return f"udt_set_field({obj}, {node.target.attr!r}, {val})"
            return ""

        name = node.target.id
        # Library stub object: ``x = lib.ctor(...)`` with no inlined library
        # method for ``ctor``. Interpret returns a chainable stub whose
        # ``size``/``length``/``len`` are 0; remember the name so a stub field
        # size (``zigZag.pivots.size()``) reaches the same runtime.error.
        _rhs = getattr(node, "value", None)
        if self._is_unknown_library_call(_rhs):
            self.library_stub_vars.add(name)
        else:
            self.library_stub_vars.discard(name)
        if (
            not self.in_function
            and not self.object_mode
            and getattr(node, "mode", None) is None
            and name in self._unused_hline_targets
            and isinstance(node.value, ast.Call)
        ):
            hline_code = self._emit_assigned_hline(node.value, name)
            if hline_code is not None:
                return hline_code
        if self._ast_is_numeric(getattr(node, "value", None)):
            self.numeric_locals.add(name)
        else:
            self.numeric_locals.discard(name)
        is_var = hasattr(node, "mode") and isinstance(node.mode, (ast.Var, ast.VarIp))
        is_varip = hasattr(node, "mode") and isinstance(node.mode, ast.VarIp)
        if is_varip:
            self.varip_vars.add(name)

        type_node_early = getattr(node, "type", None)
        type_id_early = type_node_early.id if isinstance(type_node_early, ast.Name) else None
        if type_id_early and type_id_early in self.enum_types:
            self.object_mode = True
            self.scalar_vars.add(name)
            self.arrays.discard(f"{name}_arr")
            if isinstance(node.value, (ast.ForTo, ast.ForIn, ast.While)):
                return self._emit_loop_assign(name, node.value)
            val = self.visit(node.value)
            if is_var:
                return f"if {self._var_init_cond(is_varip, name)}:\n    {name} = {val}"
            return f"{name} = {val}"

        # Pine for/while used as an expression: last body value → target.
        if isinstance(node.value, (ast.ForTo, ast.ForIn, ast.While)):
            if self.in_function:
                self.local_vars.add(name)
                target_store = self._py_ident(name)
            else:
                self.arrays.add(f"{name}_arr")
                target_store = f"{name}_arr[__bar_idx]"
            return self._emit_loop_assign(target_store, node.value)

        # Pine switch-expression RHS with side-effect arms → statement assign.
        # ``x = switch …`` must not emit ``x = if cond:`` (invalid Python).
        if isinstance(node.value, ast.Switch):
            cases = list(node.value.cases or [])
            pure = all(self._switch_case_is_expr(c) for c in cases)
            if self.in_function:
                self.local_vars.add(name)
                target_store = self._py_ident(name)
            else:
                self.arrays.add(f"{name}_arr")
                target_store = f"{name}_arr[__bar_idx]"
            if not pure:
                return self._emit_switch_assign(target_store, node.value)
            val = self.visit(node.value)
        # Pine if-expression RHS with side effects → statement-form assign.
        # Pure if-exprs lower to ternaries here (and via visit_If).
        elif isinstance(node.value, ast.If):
            tern = self._try_if_as_ternary(node.value)
            if tern is None:
                # Multi-stmt branches: emit if that writes the target.
                # UDFs are module-scope — locals must not become script ``*_arr``.
                if self.in_function:
                    self.local_vars.add(name)
                    target_store = self._py_ident(name)
                else:
                    self.arrays.add(f"{name}_arr")
                    target_store = f"{name}_arr[__bar_idx]"
                return self._emit_if_assign(target_store, node.value)
            val = tern
        else:
            val = self.visit(node.value)
        self._bind_plot_var(name, node.value)
        # ta.dmi → 3-tuple; single-target series store must keep a float (ADX).
        val = self._dmi_as_scalar(val)

        # Explicit type annotation: `color x = …` / `string s = …`
        type_node = getattr(node, "type", None)
        type_id = type_node.id if isinstance(type_node, ast.Name) else None
        typed_stringy = type_id in ("color", "string", "str")
        # Explicit numeric/bool annotations must stay float64 series even when the
        # visited RHS contains string comparisons (switch Ma == 'EMA', UDT keys, …).
        typed_numeric = type_id in ("float", "int", "bool")
        # Drawing / table handles must never land in float64 series
        # (numpy float() on dict → TypeError).
        typed_drawing = type_id in (
            "line",
            "label",
            "box",
            "table",
            "polyline",
            "linefill",
            "hline",
        )
        typed_collection = self._is_typed_matrix_or_array(type_node)
        typed_udt = type_id is not None and type_id in self.udt_types
        typed_chart_point = self._is_chart_point_type(type_node)

        if self.in_function:
            self.local_vars.add(name)
            # Shadow UDF name: ``mama = mama(...)`` must not rebind the function
            if name in self.user_funcs and name not in self.ident_map:
                self.ident_map[name] = f"{self._safe_ident(name)}__loc"
            py = self._py_ident(name)
            # Persistent UDF locals (history series or ``var``) write through state arrs.
            # Check before sequence early-return so ``var arr = array.new…`` persists.
            if name in self.series_locals:
                # Drawing / UDT / list handles must not go into float64 series-local arrays
                looks_obj = bool(
                    val
                    and (
                        "__drawings" in val
                        or val.startswith("{")
                        or val.startswith("[")
                        or "'kind':" in val
                        or '"kind":' in val
                        or "array_" in val
                        or self._val_looks_like_udt_dict(val)
                        or self._call_returns_udt(node.value)
                        or (hasattr(self, "_rhs_is_sequence") and self._rhs_is_sequence(node.value, val))
                    )
                )
                typed_obj = type_id in (
                    "line",
                    "label",
                    "box",
                    "table",
                    "polyline",
                    "linefill",
                    "hline",
                    "color",
                    "string",
                    "str",
                ) or (type_id is not None and type_id in self.udt_types)
                # Typed array: ``var chart.point[] pivotsH`` — type is Subscript
                type_is_array = type_node is not None and type(type_node).__name__ in (
                    "Subscript",
                    "Specialize",
                )
                # ``var tC = color.rgb(...)`` / hex literals — not float64 (set06 13712).
                looks_stringy = bool(
                    not typed_numeric
                    and (
                        typed_stringy
                        or self._is_stringy_value(node.value)
                        or self._call_returns_string(node.value)
                        or (self._looks_like_string_expr(val) and not isinstance(node.value, (ast.BinOp, ast.UnaryOp)))
                    )
                )
                if (
                    looks_obj
                    or typed_obj
                    or typed_drawing
                    or typed_collection
                    or typed_udt
                    or typed_chart_point
                    or type_is_array
                    or looks_stringy
                ):
                    self.object_mode = True
                    # Track object-dtype UDF state only — do NOT add to global
                    # udt_vars (that would make free-scalar lineLast resolve as
                    # lineLast_arr[__bar_idx] in other UDFs / the bar loop).
                    if not hasattr(self, "object_series_locals"):
                        self.object_series_locals = set()
                    self.object_series_locals.add(name)
                    self.local_sequence_vars.add(name)
                # ``var`` init: only on first bar, else carry previous value (aliases
                # list handles so array.push mutations accumulate across bars).
                sl_arr = self._series_local_arr(name)
                if is_var or name in getattr(self, "var_locals", set()):
                    return f"{sl_arr}[__bar_idx] = {val} if {self._var_init_cond(is_varip, name)} else {sl_arr}[__bar_idx - 1]"
                return f"{sl_arr}[__bar_idx] = {val}"
            if self._is_map_new(node.value) or self._is_typed_map(type_node):
                self.object_mode = True
                self.map_vars.add(name)
                self.local_sequence_vars.add(name)
                rhs = "{}" if self._is_map_new(node.value) else val
                return f"{py} = {rhs}"
            # Array/list handles inside UDFs must be tracked as sequence locals
            # so the UDF is marked sequence-returning (knn → nearest_neighbors).
            if hasattr(self, "_rhs_is_sequence") and self._rhs_is_sequence(node.value, val):
                self.object_mode = True
                self.local_sequence_vars.add(name)
                return f"{py} = {val}"
            if not typed_numeric and (
                typed_stringy
                or self._is_stringy_value(node.value)
                or (isinstance(node.value, ast.Constant) and isinstance(node.value.value, str))
            ):
                self.string_scalars.add(name)
            # UDT locals (``sig = Signal.new()``) must mark ``udt_vars`` so the
            # UDF is classified as object-returning (plot(s.strength) / ``s = f()``).
            if typed_udt or self._looks_like_udt_ctor(node.value) or self._val_looks_like_udt_dict(val):
                self.object_mode = True
                self._note_udt_var(name, type_id if typed_udt else self._infer_udt_type(node.value))
            return f"{py} = {val}"

        # Script-level: never rebind numpy ``np`` / Pine ``na`` in the bar loop.
        if name in self._MODULE_SHADOW_IDENTS:
            name = self._protect_module_shadow(name)

        # Script-level shadow of a UDF (``dmx = dmx(period)``) → rename store target
        # so the call stays bound to the function while the result is a local.
        # ``_pre_func_names`` covers a UDF declared *after* this input/variable.
        if name in self.user_funcs or name in self._pre_func_names:
            loc = f"{self._safe_ident(name)}__loc"
            self.ident_map[name] = loc
            self.object_mode = True
            self.scalar_vars.add(loc)
            self.arrays.discard(f"{name}_arr")
            self.arrays.discard(f"{loc}_arr")
            if is_var:
                return f"if {self._var_init_cond(is_varip, name)}:\n    {loc} = {val}"
            return f"{loc} = {val}"

        # `var table t = na` / `label l = na` / `matrix m = f()` → scalar handle
        if typed_drawing or typed_collection:
            self.object_mode = True
            # A typed handle named ``X_arr`` (``var float[] ph_arr``) collides
            # with the series buffer for Pine series ``X`` (also ``X_arr``):
            # both lower to the same Python identifier and the per-bar series
            # write ``X_arr[__bar_idx]`` hits IndexError on the user's short
            # list. Rename the *user handle* to ``X_arr__hdl`` so the series
            # buffer keeps the bare ``X_arr`` name; reads resolve via
            # ``ident_map`` (no-op for handles not ending in ``_arr``).
            if name.endswith("_arr"):
                py = f"{name}__hdl"
                self.ident_map[name] = py
                self.scalar_vars.add(py)
                self.arrays.discard(f"{name}_arr")
                if is_var:
                    return f"if {self._var_init_cond(is_varip, name)}:\n    {py} = {val}"
                return f"{py} = {val}"
            self.scalar_vars.add(name)
            self.arrays.discard(f"{name}_arr")
            if is_var:
                return f"if {self._var_init_cond(is_varip, name)}:\n    {name} = {val}"
            return f"{name} = {val}"

        # `var MyState s = na` / `var chart.point p = na` → object-dtype series
        if typed_udt or typed_chart_point:
            self.object_mode = True
            self._note_udt_var(
                name,
                type_id if typed_udt else (self._infer_udt_type(node.value) or "chart.point"),
            )
            self.arrays.add(f"{name}_arr")
            if is_var:
                return (
                    f"if {self._var_init_cond(is_varip, name)}:\n"
                    f"    {name}_arr[__bar_idx] = {val}\n"
                    f"else:\n"
                    f"    {name}_arr[__bar_idx] = {name}_arr[__bar_idx - 1]"
                )
            return f"{name}_arr[__bar_idx] = {val}"

        # UDF/list/array handle RHS → scalar handle (never float64 series)
        # Includes ``arr = [1, 2, 3]`` and ``a = f()`` when f returns a tuple.
        if hasattr(self, "_rhs_is_sequence") and self._rhs_is_sequence(node.value, val):
            self.object_mode = True
            # A sequence/array handle named ``X_arr`` (``var float[] ph_arr``)
            # collides with the series buffer for Pine series ``X`` (also
            # ``X_arr``): both lower to the same Python identifier and the
            # per-bar series write ``X_arr[__bar_idx]`` hits IndexError on the
            # user's short list. At script scope rename the *user handle* to
            # ``X_arr__hdl`` so the series buffer keeps the bare ``X_arr``; reads
            # resolve via ``ident_map`` (no-op for handles not ending in ``_arr``
            # or for UDF-local sequences, which never collide with script series).
            py = name
            if name.endswith("_arr") and not self.in_function:
                py = f"{name}__hdl"
                self.ident_map[name] = py
            self.scalar_vars.add(py)
            self.arrays.discard(f"{name}_arr")
            inferred = self._infer_udt_type(node.value)
            if inferred:
                self.udt_var_types[name] = inferred
            if self.in_function:
                self.local_vars.add(name)
                self.local_sequence_vars.add(name)
                return f"{self._py_ident(name)} = {val}"
            if is_var:
                if is_varip:
                    return f"if {py} is None or __isrealtime:\n    {py} = {val}"
                return f"if {py} is None:\n    {py} = {val}"
            return f"{py} = {val}"

        # String / non-numeric const → scalar (object mode), not float series
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            self.object_mode = True
            self.scalar_vars.add(name)
            self.string_scalars.add(name)
            if is_var:
                return f"if {self._var_init_cond(is_varip, name)}:\n    {name} = {val}"
            return f"{name} = {val}"

        # String/color RHS: bar-constant → scalar; per-bar (ternary colors, …) →
        # object-dtype series. Avoids float64 stores like m_arr[i] = 'EMA' or
        # color_arr[i] = '#22AB94' (TypingError setitem unicode / str→float).
        # Skip when the Pine type is explicitly numeric/bool.
        # Prefer AST stringiness; the visited-string heuristic is only a fallback
        # for color hex that AST missed — never override structured numeric
        # ternaries/switches (``f('SMA') ? sma() : ema()`` has quotes in cond).
        # A UDT constructor/copy may carry color/string fields; the visited dict
        # contains quoted hex, which must not classify the *variable* as stringy.
        is_udt_handle_rhs = self._looks_like_udt_ctor(node.value) or self._looks_like_udt_copy(node.value)
        is_stringy_rhs = False
        if not typed_numeric and not is_udt_handle_rhs:
            if typed_stringy or self._is_stringy_value(node.value):
                is_stringy_rhs = True
            elif self._call_returns_string(node.value):
                is_stringy_rhs = True
            elif self._looks_like_string_expr(val) and not isinstance(node.value, (ast.BinOp, ast.UnaryOp)):
                # Conditional/Switch/Call returning size.tiny / color / string OK.
                # Quotes in *conditions* already stripped by _looks_like_string_expr.
                is_stringy_rhs = True
        if is_stringy_rhs:
            self.object_mode = True
            if not typed_stringy and self._is_bar_constant_stringy(node.value):
                self.scalar_vars.add(name)
                self.string_scalars.add(name)
                if is_var:
                    return f"if {self._var_init_cond(is_varip, name)}:\n    {name} = {val}"
                return f"{name} = {val}"
            # Per-bar string/color series (e.g. close > open ? color.green : color.red)
            # Also `color x = f()` where UDF returns a color string.
            self.string_series.add(name)
            arr_n = self._series_arr_name(name)
            self.arrays.add(arr_n)
            if is_var:
                return (
                    f"if {self._var_init_cond(is_varip, name)}:\n"
                    f"    {arr_n}[__bar_idx] = {val}\n"
                    f"else:\n"
                    f"    {arr_n}[__bar_idx] = {arr_n}[__bar_idx - 1]"
                )
            return f"{arr_n}[__bar_idx] = {val}"

        # Map / scalar object vars (var m = map.new...)
        if name in self.map_vars or name in self.scalar_vars:
            if is_var:
                return f"if {self._var_init_cond(is_varip, name)}:\n    {name} = {val}"
            return f"{name} = {val}"

        # Existing string series re-assign / already tracked
        if name in self.string_series:
            self.object_mode = True
            arr_n = self._series_arr_name(name)
            self.arrays.add(arr_n)
            if is_var:
                return (
                    f"if {self._var_init_cond(is_varip, name)}:\n"
                    f"    {arr_n}[__bar_idx] = {val}\n"
                    f"else:\n"
                    f"    {arr_n}[__bar_idx] = {arr_n}[__bar_idx - 1]"
                )
            return f"{arr_n}[__bar_idx] = {val}"

        # Detect map.new / typed ``map<K,V>`` *before* bare ``{}`` is classified
        # as a UDT/object handle (map.new lowers to ``{}`` which would otherwise
        # become m_arr series).
        if self._is_map_new(node.value) or self._is_typed_map(type_node):
            self.object_mode = True
            self.map_vars.add(name)
            self.arrays.discard(f"{name}_arr")
            rhs = "{}" if self._is_map_new(node.value) else val
            if is_var:
                return f"if {self._var_init_cond(is_varip, name)}:\n    {name} = {rhs}"
            return f"{name} = {rhs}"

        # UDT series / chart.point dict / udt_index handle / UDT ref (p2 = p1)
        # / Type.copy(p1) (shallow dict clone) / UDF returning Type.new(...)
        # Drawing/table handles lower to a ``{'kind': …}`` dict that would trip
        # ``_looks_like_object_handle_expr`` — they are *scalar* handles (see the
        # drawing branch below), never a per-bar series.
        rhs_is_drawing = self._is_drawing_new(node.value) or self._looks_like_drawing_handle_expr(val)
        rhs_is_udt_name = isinstance(node.value, ast.Name) and node.value.id in self.udt_vars
        if not rhs_is_drawing and (
            name in self.udt_vars
            or self._looks_like_udt_ctor(node.value)
            or self._looks_like_udt_copy(node.value)
            or self._looks_like_object_handle_expr(val)
            or self._val_looks_like_udt_dict(val)
            or self._call_returns_udt(node.value)
            or self._infer_udt_type(node.value) is not None
            or rhs_is_udt_name
        ):
            self.object_mode = True
            inferred = self._infer_udt_type(node.value)
            if inferred is None and rhs_is_udt_name:
                inferred = self.udt_var_types.get(node.value.id)
            self._note_udt_var(name, inferred)
            self.arrays.add(f"{name}_arr")
            if is_var:
                return (
                    f"if {self._var_init_cond(is_varip, name)}:\n"
                    f"    {name}_arr[__bar_idx] = {val}\n"
                    f"else:\n"
                    f"    {name}_arr[__bar_idx] = {name}_arr[__bar_idx - 1]"
                )
            return f"{name}_arr[__bar_idx] = {val}"

        # array.new*/from/copy/slice / matrix.new* / drawing handles → scalar
        if self._is_drawing_new(node.value) or self._looks_like_drawing_handle_expr(val):
            self.object_mode = True
            self.scalar_vars.add(name)
            self.arrays.discard(f"{name}_arr")
            if is_var:
                return f"if {self._var_init_cond(is_varip, name)}:\n    {name} = {val}"
            return f"{name} = {val}"

        if self._is_array_or_matrix_handle(node.value):
            self.object_mode = True
            # A user array literally named ``X_arr`` (``var float[] ph_arr``)
            # collides with the series buffer for a Pine series ``X`` (also
            # ``X_arr``): both would lower to the same Python identifier and the
            # per-bar series write ``X_arr[__bar_idx]`` hits IndexError on the
            # user's short list. Rename the *user handle* to ``X_arr__hdl`` so
            # the series buffer keeps the bare ``X_arr`` name. The Pine name is
            # threaded via ``ident_map`` so reads (``array.get(ph_arr, 0)``)
            # still resolve to the handle; a no-op for arrays not ending in
            # ``_arr``.
            if name.endswith("_arr"):
                py = f"{name}__hdl"
                self.ident_map[name] = py
                self.scalar_vars.add(py)
                self.arrays.discard(f"{name}_arr")
                if is_var:
                    return f"if {self._var_init_cond(is_varip, name)}:\n    {py} = {val}"
                return f"{py} = {val}"
            self.scalar_vars.add(name)
            self.arrays.discard(f"{name}_arr")
            if is_var:
                return f"if {self._var_init_cond(is_varip, name)}:\n    {name} = {val}"
            return f"{name} = {val}"

        # Sequence / list RHS must not land in float64 series
        # ("setting an array element with a sequence")
        if self._looks_like_sequence_expr(val) or self._is_sequence_producing_call(node.value):
            self.object_mode = True
            self.scalar_vars.add(name)
            self.arrays.discard(f"{name}_arr")
            if is_var:
                return f"if {self._var_init_cond(is_varip, name)}:\n    {name} = {val}"
            return f"{name} = {val}"

        # Non-numeric cast results / opaque object handles → safe float series
        if val and (val.startswith("safe_float(") or val.startswith("safe_int(")):
            self.object_mode = True
            self.arrays.add(f"{name}_arr")
            if is_var:
                return f"{name}_arr[__bar_idx] = {val} if {self._var_init_cond(is_varip, name)} else {name}_arr[__bar_idx-1]"
            return f"{name}_arr[__bar_idx] = {val}"

        if not val:
            return ""

        self.arrays.add(f"{name}_arr")
        # Coerce suspicious RHS into float series via safe cast (object mode)
        store_val = val
        if not self.in_function and (
            not self._is_safe_numeric_expr(val)
            or self._looks_like_sequence_expr(val)
            or self._val_looks_like_udt_dict(val)
            or self._call_returns_udt(node.value)
            or isinstance(node.value, ast.Tuple)
        ):
            self.object_mode = True
            store_val = f"safe_float({val})"
        # Track bar-constant literals / input defvals for strategy() ctor folding
        if self._looks_like_const_expr(store_val):
            self.const_like_values[name] = store_val
        if is_var:
            return f"{name}_arr[__bar_idx] = {store_val} if {self._var_init_cond(is_varip, name)} else {name}_arr[__bar_idx-1]"
        return f"{name}_arr[__bar_idx] = {store_val}"

    def _looks_like_const_expr(self, expr: str) -> bool:
        """True for numeric / string / bool Python literals usable in broker ctor."""
        s = (expr or "").strip()
        if not s:
            return False
        if s in {"True", "False", "None", "true", "false"}:
            return True
        if (s.startswith("'") and s.endswith("'")) or (s.startswith('"') and s.endswith('"')):
            return True
        # bare number (int / float / scientific)
        try:
            float(s)
            return True
        except ValueError:
            return False

    def _resolve_strategy_ctor_kwarg(self, expr: str) -> str | None:
        """Fold strategy() kwargs to const-like ctor args; drop non-const series refs.

        reference ``strategy()`` declaration params require *const* (not input/simple/series).
        PYNE still allows ``lev = input.float(10)`` then ``strategy(..., leverage=lev)``
        by folding the input's constant defval into the compile broker ctor.
        """
        import re

        s = (expr or "").strip()
        if not s:
            return None
        # strategy.cash is dual series/qty-type; ctor wants the qty-type sentinel.
        if s in {"__strategy.cash", "strategy.cash"}:
            return repr("cash")
        if self._looks_like_const_expr(s):
            return s
        m = re.fullmatch(r"([A-Za-z_]\w*)_arr\[__bar_idx\]", s)
        if m:
            return self.const_like_values.get(m.group(1))
        if re.fullmatch(r"[A-Za-z_]\w*", s):
            return self.const_like_values.get(s)
        return None

    @staticmethod
    def _compile_tf_bucket_ms(expr: str) -> float | None:
        """Parse a compile-time timeframe string literal into bucket milliseconds."""
        s = (expr or "").strip()
        if len(s) >= 2 and s[0] == s[-1] and s[0] in {"'", '"'}:
            inner = s[1:-1]
        else:
            return None
        if not inner:
            return None
        try:
            from pynescript.ast.evaluator.builtins.timeframe import timeframe_bucket_ms

            bucket = timeframe_bucket_ms(inner)
        except Exception:
            return None
        return float(bucket) if bucket is not None else None

    _STRINGY_INPUT_ATTRS = frozenset(
        {
            "string",
            "text_area",
            "color",
            "symbol",
            "timeframe",
            "session",
            # note: "source" is a series (close/hl2/…) — NOT a string
        }
    )

    _NUMERIC_INPUT_ATTRS = frozenset(
        {
            "int",
            "integer",
            "float",
            "bool",
            "source",
            "price",
            "time",
        }
    )

    _COLOR_CALL_ATTRS = frozenset({"new", "rgb", "r", "g", "b", "t", "from_gradient"})

    def _is_stringy_value(self, node) -> bool:
        """True when RHS is a string/color value that must not become float64 series."""
        if node is None:
            return False
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return True
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "color":
                return True
            if (
                isinstance(node.value, ast.Name)
                and node.value.id == "chart"
                and node.attr
                in (
                    "bg_color",
                    "fg_color",
                    "background_color",
                    "foreground_color",
                )
            ):
                return True
            return False
        if isinstance(node, ast.Name):
            if node.id in _COLOR_NAMES:
                return True
            # Only true string/color scalars — not numeric intermediates / handles
            # that also live in scalar_vars (those made basis+dev look like concat).
            return node.id in self.string_scalars or node.id in self.string_series
        if isinstance(node, ast.Conditional):
            # Ternary colors/strings: either branch stringy is enough
            return self._is_stringy_value(node.body) or self._is_stringy_value(node.orelse)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            # string concat — both sides must be stringy (numeric + scalar was FP)
            return self._is_stringy_value(node.left) or self._is_stringy_value(node.right)
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Specialize):
                f = f.value
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
                ns, attr = f.value.id, f.attr
                if ns == "input" and attr in self._STRINGY_INPUT_ATTRS:
                    return True
                if ns == "color" and attr in self._COLOR_CALL_ATTRS:
                    return True
                if ns == "str" and attr in (
                    "tostring",
                    "format",
                    "format_time",
                    "repeat",
                    "replace",
                    "replace_all",
                    "lower",
                    "upper",
                    "trim",
                    "tostring_all",
                ):
                    return True
            if isinstance(f, ast.Name) and f.id in ("str", "tostring", "string"):
                return True
            # bare input(...) — Pine AST packs kwargs as Arg(name=..., value=...)
            if isinstance(f, ast.Name) and f.id == "input":
                return self._is_stringy_input_call(node)
        return False

    def _input_call_named_args(self, node) -> dict[str, object]:
        """Extract name→expr from a Pine ``input``/``input.*`` Call node."""
        out: dict[str, object] = {}
        for raw in getattr(node, "args", ()) or []:
            if hasattr(raw, "name") and getattr(raw, "name", None) and hasattr(raw, "value"):
                out[str(raw.name)] = raw.value
            elif not out and not hasattr(raw, "name"):
                # first bare positional is often defval for input(defval, title)
                out.setdefault("defval", raw if not hasattr(raw, "value") else raw.value)
        for kw in getattr(node, "keywords", ()) or ():
            if getattr(kw, "arg", None):
                out[str(kw.arg)] = kw.value
        return out

    def _is_stringy_input_call(self, node) -> bool:
        """True only for string/color/symbol inputs — not int/float/bool/source."""
        named = self._input_call_named_args(node)
        type_expr = named.get("type")
        if isinstance(type_expr, ast.Attribute) and isinstance(type_expr.value, ast.Name):
            if type_expr.value.id == "input" and type_expr.attr in self._NUMERIC_INPUT_ATTRS:
                return False
            if type_expr.value.id == "input" and type_expr.attr in self._STRINGY_INPUT_ATTRS:
                return True
        defval = named.get("defval")
        if defval is not None:
            if isinstance(defval, ast.Constant) and isinstance(defval.value, str):
                return True
            if isinstance(defval, ast.Constant) and isinstance(defval.value, (int, float, bool)):
                return False
            if isinstance(defval, ast.Name) and defval.id in (
                "close",
                "open",
                "high",
                "low",
                "volume",
                "hl2",
                "hlc3",
                "ohlc4",
                "true",
                "false",
            ):
                return False
            # color / string names
            if self._is_stringy_value(defval):
                return True
            return False
        # input("title only") / input with sole string positional → stringy
        args = list(getattr(node, "args", ()) or [])
        if len(args) == 1:
            a0 = args[0]
            aval = a0.value if hasattr(a0, "value") and getattr(a0, "name", None) is None else a0
            if hasattr(a0, "name") and a0.name:  # keyword-only single arg
                aval = a0.value
            if isinstance(aval, ast.Constant) and isinstance(aval.value, str):
                # title= alone is not a string input; bare input("hello") is
                if hasattr(a0, "name") and a0.name in ("title", "tooltip", "group", "inline"):
                    return False
                return True
        return False

    def _is_bar_constant_stringy(self, node) -> bool:
        """True for string/color values that do not change per bar (safe as scalars)."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return True
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "color":
                return True
            if (
                isinstance(node.value, ast.Name)
                and node.value.id == "chart"
                and node.attr
                in (
                    "bg_color",
                    "fg_color",
                    "background_color",
                    "foreground_color",
                )
            ):
                return True
            return False
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Specialize):
                f = f.value
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
                ns, attr = f.value.id, f.attr
                if ns == "input" and attr in self._STRINGY_INPUT_ATTRS:
                    return True
                # color.new/rgb with constant-ish args still treated as scalar rebind
                if ns == "color" and attr in self._COLOR_CALL_ATTRS:
                    return True
            return False
        if isinstance(node, ast.Name):
            if node.id in _COLOR_NAMES:
                return True
            return node.id in self.scalar_vars
        # Conditional / BinOp concat / series refs → per-bar
        return False

    @staticmethod
    def _is_quoted_string_expr(val: str) -> bool:
        """Belt-and-suspenders: visited Python expr is a string literal."""
        if not isinstance(val, str) or len(val) < 2:
            return False
        return (val[0] == val[-1] == "'") or (val[0] == val[-1] == '"')

    @staticmethod
    def _looks_like_string_expr(val: str) -> bool:
        """Heuristic on visited Python: string/color literals, ternaries of strings.

        String *comparisons* inside conditions (``x == 'SMA'``) must not mark a
        numeric ternary as stringy. That mis-classification forced float series
        (e.g. ``signal = type == \"SMA\" ? sma(...) : ema(...)``) into
        ``dtype=object`` and broke njit helpers like ``numba_crossover``.
        """
        import re

        if not isinstance(val, str) or not val:
            return False
        # Drawing handles / dict events contain quotes but are not string series
        if "__drawings" in val or "'kind':" in val or '"kind":' in val:
            return False
        if val.startswith("numba_store(") or val.startswith("numba_store_src("):
            return False
        if CompilerVisitor._is_quoted_string_expr(val):
            return True
        # Color hex literals are always string/color series values
        if re.search(r"""['\"]#""", val):
            return True
        if ("'" not in val and '"' not in val) or " if " not in val:
            return False
        # Strip non-result quote uses so only ternary *result* branches remain:
        # - comparisons: ``== 'SMA'``, ``(Ma) == ('EMA')``, ``'EMA' != x``
        # - membership: ``in ['a','b']`` / ``in ('a','b')``
        # - dict/list keys from UDT field access: ``__u['BUY']``, ``{'__type__': ...}``
        _q = r"""['\"][^'\"]*['\"]"""
        stripped = re.sub(
            rf"""(?:==|!=|<=|>=|<|>)\s*\(?\s*{_q}\s*\)?""",
            " ",
            val,
        )
        stripped = re.sub(
            rf"""\(?\s*{_q}\s*\)?\s*(?:==|!=|<=|>=|<|>)""",
            " ",
            stripped,
        )
        stripped = re.sub(r"""\bin\s*\[[^\]]*\]""", " ", stripped)
        stripped = re.sub(r"""\bin\s*\([^)]*\)""", " ", stripped)
        # UDT / dict key and __type__ metadata (not series string values)
        stripped = re.sub(r"""\[['\"][^'\"]*['\"]\]""", " ", stripped)
        stripped = re.sub(r"""['\"]__type__['\"]\s*:""", " ", stripped)
        stripped = re.sub(r"""['\"]kind['\"]\s*:""", " ", stripped)
        # Call-arg string tags: f('Swish', …) / equal('Step', method) — condition only
        stripped = re.sub(
            r"""\b[A-Za-z_][\w]*\s*\(\s*['\"][^'\"]*['\"]""",
            " f( ",
            stripped,
        )
        # Remaining quotes → string/color result branches
        # e.g. ('buy' if cond else 'sell') or (c_arr[i] if f else 'red')
        return ("'" in stripped) or ('"' in stripped)

    def _is_drawing_new(self, node) -> bool:
        """True when RHS is a drawing constructor / handle (not a float series)."""
        if not isinstance(node, ast.Call):
            return False
        f = node.func
        if isinstance(f, ast.Specialize):
            f = f.value
        if isinstance(f, ast.Name) and f.id in (
            "hline",
            "bgcolor",
            "barcolor",
            "fill",
            "plotshape",
            "plotchar",
            "plotarrow",
        ):
            return True
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            if f.value.id in ("label", "line", "box", "table", "polyline", "linefill") and f.attr == "new":
                return True
            if f.value.id == "line" and f.attr == "fill":
                return True
        return False

    @staticmethod
    def _looks_like_drawing_handle_expr(val: str | None) -> bool:
        """Visited expr that yields a drawing/table handle dict (not a float)."""
        if not isinstance(val, str) or not val:
            return False
        s = val.strip()
        if "__drawings.append" in s:
            return True
        if "'kind':" in s or '"kind":' in s:
            return True
        return False

    @staticmethod
    def _has_toplevel_comma(s: str) -> bool:
        """True if ``s`` contains a comma outside nested (), [], {}."""
        depth = 0
        for ch in s:
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                return True
        return False

    @staticmethod
    def _is_chart_point_type(type_node) -> bool:
        """True for Pine ``chart.point`` (or bare ``point``) type annotations.

        ``var chart.point lastH = na`` must allocate ``dtype=object`` series, not
        float64 — otherwise assigning a point dict raises
        ``TypeError: float() argument … not 'dict'``.
        """
        if type_node is None:
            return False
        if isinstance(type_node, ast.Name) and type_node.id == "point":
            return True
        if isinstance(type_node, ast.Attribute) and type_node.attr == "point":
            return isinstance(type_node.value, ast.Name) and type_node.value.id == "chart"
        return False

    @staticmethod
    def _looks_like_object_handle_expr(val: str) -> bool:
        """Dict / UDT / chart.point / udt_index handle — never float64 series."""
        if not isinstance(val, str) or not val:
            return False
        s = val.strip()
        if s.startswith("{") and s.endswith("}"):
            return True
        if s.startswith("udt_index("):
            return True
        # Type.copy / shallow clone emit ``(dict(x) if isinstance(x, dict) else …)``
        if s.startswith("dict(") or s.startswith("(dict("):
            return True
        if "'__type__':" in s or '"__type__":' in s:
            return True
        if "'kind':" in s or '"kind":' in s:
            return True
        return False

    @staticmethod
    def _looks_like_sequence_expr(val: str) -> bool:
        """Visited Python expr that is a list/tuple literal or slice (sequence).

        Parenthesized arithmetic with commas only inside call args — e.g.
        ``(mult * numba_stdev_inc(src, n, i, st))`` — must NOT count as a tuple.
        """
        if not isinstance(val, str):
            return False
        s = val.strip()
        if s.startswith("[") and s.endswith("]"):
            # list literal only when top-level commas or empty/single elem without call shape
            inner = s[1:-1].strip()
            if not inner:
                return True
            if CompilerVisitor._has_toplevel_comma(inner):
                return True
            # bare `[x]` single-element list (not `arr[idx]` — those don't wrap whole expr)
            if not any(op in inner for op in ("(", ")", "+", "-", "*", "/", "%", "==", "!=", "<", ">")):
                return True
            return False
        if s.startswith("(") and s.endswith(")") and "," in s:
            inner = s[1:-1]
            if " if " not in inner and " else " not in inner:
                # Tuple only if comma is top-level: `(a, b)` not `(f(a, b))`
                if CompilerVisitor._has_toplevel_comma(inner):
                    return True
        # array.concat / extend lambdas return list handles
        if ".extend(" in s or ("list(" in s and "+" in s):
            return True
        return False

    def _is_sequence_producing_call(self, node) -> bool:
        """array.from / copy / slice / concat etc. produce sequence handles."""
        if not isinstance(node, ast.Call):
            return False
        f = node.func
        if isinstance(f, ast.Specialize):
            f = f.value
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            if f.value.id == "array" and f.attr in (
                "from",
                "copy",
                "slice",
                "concat",
                "new",
                "new_float",
                "new_int",
                "new_bool",
                "new_string",
                "new_color",
                "range",
                "sort_indices",
                "standardize",
                "normalized",
            ):
                return True
            if f.value.id == "matrix" and (f.attr.startswith("new") or f.attr in _MATRIX_HANDLE_ATTRS):
                return True
            if f.value.id == "str" and f.attr == "split":
                return True
            # map.keys / map.values return array handles (not float series)
            if f.value.id == "map" and f.attr in ("keys", "values", "copy"):
                # copy is a map handle; keys/values are arrays — both object
                return f.attr in ("keys", "values")
            if f.attr in ("sequence_from_series", "sequence_float"):
                return True
        if isinstance(f, ast.Attribute) and f.attr in (
            "concat",
            "copy",
            "slice",
            "from",
            "sort_indices",
            "standardize",
            "normalized",
            "row",
            "col",
            "submatrix",
            "remove_row",
            "remove_col",
            "remove_column",
            "keys",
            "values",
            "kron",
            "transpose",
            "inv",
            "pinv",
            "mult",
            "diff",
            "pow",
            "reshape",
            "split",
        ):
            # UDT Type.copy / instance.copy yield dict handles, not arrays
            if isinstance(f.value, ast.Name) and (f.value.id in self.udt_types or f.value.id in self.udt_vars):
                return False
            # map.copy is a map handle (not a sequence); keys/values are arrays
            if f.attr == "copy" and isinstance(f.value, ast.Name) and f.value.id == "map":
                return False
            if f.attr in ("keys", "values"):
                return True
            return True
        if isinstance(f, ast.Name) and f.id in (
            "sequence_from_series",
            "str_split",
            "array_range",
            "array_sort_indices",
            "array_standardize",
            "array_normalized",
            "matrix_remove_row",
            "matrix_remove_col",
            "map_keys",
            "map_values",
        ):
            return True
        return False

    @staticmethod
    def _strip_series_index_loads(expr: str) -> str:
        """Replace ``name_arr[...]`` (balanced brackets) with ``0.0`` for safety scans."""
        out: list[str] = []
        i = 0
        n = len(expr)
        ident_re = re.compile(r"[A-Za-z_][A-Za-z0-9_]*_arr")
        while i < n:
            m = ident_re.match(expr, i)
            if m and m.end() < n and expr[m.end()] == "[":
                # Walk balanced [...]
                j = m.end() + 1
                depth = 1
                while j < n and depth:
                    ch = expr[j]
                    if ch == "[":
                        depth += 1
                    elif ch == "]":
                        depth -= 1
                    j += 1
                if depth == 0:
                    out.append("0.0")
                    i = j
                    continue
            out.append(expr[i])
            i += 1
        return "".join(out)

    def _is_safe_numeric_expr(self, val: str) -> bool:
        """Heuristic: visited expr is safe to store in float64 / use under njit float().

        Accepts compound arithmetic of series loads, history ternaries, and
        ``numba_*`` / ``np.*`` calls so scripts like ``plot(ta.sma(close,a)*b)``
        and ``for i = 0 to n: s := s + close[i]`` stay on the nopython path.
        """
        if not isinstance(val, str) or not val:
            return False
        s = val.strip()
        if s in ("np.nan", "True", "False"):
            return True
        if s in ("None",):
            return False
        # Tuple / list literals must not land in float64 (``z := [1, 2]``).
        if self._looks_like_sequence_expr(s):
            return False
        # UDT / object dict handles — never ``float({...})``.
        if "__type__" in s or (s.startswith("{") and s.endswith("}")):
            return False
        for uf in getattr(self, "func_returns_udt", set()):
            if re.search(rf"\b{re.escape(uf)}\s*\(", s):
                return False
        for uf in getattr(self, "func_returns_sequence", set()):
            if re.search(rf"\b{re.escape(uf)}\s*\(", s):
                return False
        # UDT field-read / walrus bind is never a float64 scalar.
        if "__u :=" in s or "isinstance(__u" in s or "udt_get_field(" in s:
            return False
        try:
            float(s)
            return True
        except ValueError:
            pass
        if s in (
            "__bar_idx",
            "n_bars",
            "__isrealtime",
            "__isconfirmed",
            "__ishistory",
            "__isnew",
        ):
            return True
        if s.startswith("float(__bar_idx") or s.startswith("float(n_bars"):
            return True
        # Pure numba_/np.* calls (and compounds that only wrap them) are numeric.
        # ``(numba_dmi_inc(...))[2]`` is the ADX scalar picked for non-unpack stores.
        if s.startswith("numba_") or s.startswith("np.") or (s.startswith("(numba_") and s.endswith("]")):
            # Tuple-returning builtins (macd/dmi/supertrend/…) are not a float64
            # series element unless explicitly indexed ``(...)``[k]``.
            if not s.endswith("]"):
                for _mc in self._TUPLE_NUMBA_CALLS:
                    if re.search(rf"\b{re.escape(_mc)}\s*\(", s):
                        return False
            # Still reject if string/object helpers sneaked in as args.
            if re.search(r"\b(safe_float|safe_int|nz_py|store_src_py|udt_|str\()\b", s):
                return False
            if "'" in s or '"' in s or "{" in s:
                return False
            return True
        # Bare identifiers: only known numeric loop counters / never handles.
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s):
            if s in self.loop_counters:
                return True
            if s in self.user_funcs or s in self.scalar_vars or s in self.map_vars:
                return False
            if s in self.string_series or s in self.udt_vars or s in self.string_scalars:
                return False
            # Unknown bare name might be a function or handle — not safe
            return False

        # Object / string helpers force the Python path (not njit-safe).
        if "'" in s or '"' in s or "{" in s:
            return False
        if re.search(
            r"\b(str|dict|list|append|__drawings|__type__|safe_float|safe_int|"
            r"nz_py|store_src_py|udt_index|udt_set_field|safe_iter|safe_period|"
            r"safe_len|str_)\b",
            s,
        ):
            return False

        # Reject string/UDT series buffers anywhere in the expression.
        for name in self.string_series | self.udt_vars:
            if re.search(rf"\b{re.escape(name)}_arr\b", s):
                return False

        # UDF names (call or bare) are not known-numeric unless classified.
        numeric_udfs = getattr(self, "func_returns_numeric", set())
        for uf in self.user_funcs:
            if uf in numeric_udfs:
                continue
            if re.search(rf"\b{re.escape(uf)}\b", s):
                return False
        for py_name in getattr(self, "func_name_map", {}).values():
            if py_name and py_name in numeric_udfs:
                continue
            if py_name and re.search(rf"\b{re.escape(py_name)}\s*\(", s):
                return False

        # All callees must be numeric-safe under njit.
        # Match ``np.tanh`` / ``numba_sma_inc`` as a single callee token.
        # Ternaries look like ``if (`` / ``and (`` — those keywords are not calls.
        _ALLOWED_CALLEES = frozenset(
            {
                "float",
                "int",
                "bool",
                "abs",
                "min",
                "max",
                "sum",
                "len",
                "range",
                "numba_store",
                "numba_store_src",
                # na-safe bool/not/iff. Overloaded for nopython.
                "pine_bool",
                "pine_not",
                "pine_iff",
            }
        )
        _KW_NOT_CALLS = frozenset({"if", "else", "and", "or", "not", "in", "is", "for", "while", "lambda"})
        for m in re.finditer(r"\b((?:np\.)?[A-Za-z_][A-Za-z0-9_]*)\s*\(", s):
            callee = m.group(1)
            if callee in _KW_NOT_CALLS or callee in _ALLOWED_CALLEES:
                continue
            if callee.startswith("numba_") or callee.startswith("np."):
                continue
            if callee in getattr(self, "func_returns_numeric", set()):
                continue
            return False

        # Replace known-safe series loads with a numeric placeholder so residual
        # brackets (if any) fail closed. History uses ``name_arr[expr]`` and the
        # index may itself contain nested ``other_arr[...]`` (balanced).
        t2 = self._strip_series_index_loads(s)
        if "[" in t2 or "]" in t2:
            return False
        # ``np.round`` / ``np.nan`` leave a bare attr word after ``np.`` — drop those.
        t2 = re.sub(r"\bnp\.[A-Za-z_][A-Za-z0-9_]*", "np", t2)

        # Residual bare names must not be object handles.
        for bare in re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\b", t2):
            if bare in (
                "np",
                "nan",
                "pi",
                "e",
                "inf",
                "True",
                "False",
                "None",
                "if",
                "else",
                "and",
                "or",
                "not",
                "in",
                "is",
                "float",
                "int",
                "bool",
                "abs",
                "min",
                "max",
                "sum",
                "len",
                "range",
                "pine_bool",
                "pine_not",
                "pine_iff",
                "__bar_idx",
                "n_bars",
                # barstate flags: plain bools (loop locals or UDF ctx params)
                *self._BARSTATE_CTX,
            ):
                continue
            if bare.startswith("numba_"):
                continue
            if bare.endswith("_arr") or bare.endswith("_st") or self._is_ta_state_buf(bare):
                continue
            if bare in self.loop_counters:
                continue
            if bare in getattr(self, "func_returns_numeric", set()):
                continue
            if bare in self.user_funcs:
                return False
            if bare in self.scalar_vars or bare in self.map_vars:
                return False
            if bare in self.string_series or bare in self.udt_vars or bare in self.string_scalars:
                return False
            # Unknown free identifier — not proven numeric
            return False

        # Operators / numbers / allowed calls only
        if re.fullmatch(r"[\w\s\+\-\*/%\(\)\.\,\<\>\=\!\&\|?:]+", t2):
            return True
        return False

    def _numeric_local_name(self, name: str) -> bool:
        """True when *name* (Pine or emitted Python) is a known numeric local."""
        if name in self.numeric_locals:
            return True
        return any(pine in self.numeric_locals and py == name for pine, py in self.ident_map.items())

    def _ast_is_numeric(self, node) -> bool:
        """Conservative AST check for a numeric scalar expression (nz classifier)."""
        if node is None:
            return False
        if isinstance(node, ast.Constant):
            return isinstance(node.value, (int, float)) and not isinstance(node.value, bool)
        if isinstance(node, ast.Name):
            tag = self.udt_var_types.get(node.id)
            if tag in ("float", "int"):
                return True
            if tag is None and self._numeric_local_name(node.id):
                return True
            return node.id in ("open", "high", "low", "close", "volume", "hl2", "hlc3", "ohlc4", "hlcc4")
        if isinstance(node, ast.UnaryOp):
            return self._ast_is_numeric(getattr(node, "operand", None))
        if isinstance(node, ast.BinOp):
            return self._ast_is_numeric(getattr(node, "left", None)) and self._ast_is_numeric(
                getattr(node, "right", None)
            )
        return False

    def _is_numeric_nz_arg(self, node, expr: str) -> bool:
        """True when an ``nz`` argument can use the njit float helper."""
        if not expr:
            return False
        s = expr.strip()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s):
            tag = self.udt_var_types.get(s)
            if tag in ("float", "int"):
                return True
            return tag is None and self._numeric_local_name(s)
        if self._is_safe_numeric_expr(s):
            return True
        # Bounds-checked history load of a numeric series param:
        # ``(src[__bar_idx - k] if … else np.nan)``. The base must be a
        # series param with a numeric/absent type tag.
        hist = re.match(r"^\(([A-Za-z_][A-Za-z0-9_]*)\[__bar_idx", s)
        if hist:
            base = hist.group(1)
            tag = self.udt_var_types.get(base)
            if (
                tag in (None, "float", "int")
                and base in self.series_params
                and base not in self.string_series
                and base not in self.udt_vars
            ):
                return True
        return self._ast_is_numeric(node)

    @staticmethod
    def _looks_like_version_string(val: str) -> bool:
        """True for quoted version-like defaults such as '0.0.1' / \"1.2.3\"."""
        if not isinstance(val, str):
            return False
        s = val.strip()
        if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
            inner = s[1:-1]
            if re.fullmatch(r"\d+\.\d+\.\d+[\w\.\-]*", inner):
                return True
            if inner.count(".") >= 2 and re.fullmatch(r"[\d\.]+", inner):
                return True
        return False

    def _is_array_or_matrix_handle(self, node) -> bool:
        """True when RHS yields an array/matrix object handle (not a float series)."""
        if not isinstance(node, ast.Call):
            return False
        f = node.func
        if isinstance(f, ast.Specialize):
            f = f.value
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            if f.value.id == "array" and (
                f.attr
                in (
                    "new",
                    "from",
                    "copy",
                    "slice",
                    "concat",
                    "sort_indices",
                    "standardize",
                    "normalized",
                    "new_float",
                    "new_int",
                    "new_bool",
                    "new_string",
                    "new_color",
                    "new_line",
                    "new_label",
                    "new_box",
                    "new_table",
                    "new_linefill",
                )
                or f.attr.startswith("new_")
            ):
                return True
            if f.value.id == "matrix" and (f.attr.startswith("new") or f.attr in _MATRIX_HANDLE_ATTRS):
                return True
            if f.value.id == "str" and f.attr == "split":
                return True
        # Method form: a.concat(b) / a.copy() / a.slice(...) / m.remove_row(...) / m.kron(...)
        # Do NOT treat UDT Type.copy / udt_var.copy as array handles.
        if isinstance(f, ast.Attribute) and (
            f.attr in _MATRIX_HANDLE_ATTRS
            or f.attr
            in (
                "concat",
                "copy",
                "slice",
                "from",
                "sort_indices",
                "standardize",
                "normalized",
                "row",
                "col",
                "submatrix",
                "remove_row",
                "remove_col",
                "remove_column",
                "split",
            )
        ):
            if isinstance(f.value, ast.Name) and (f.value.id in self.udt_types or f.value.id in self.udt_vars):
                return False
            return True
        return False

    # Back-compat alias
    _is_array_or_matrix_new = _is_array_or_matrix_handle

    def _visit_tuple_assign(self, node: ast.Assign) -> str:
        """Lower ``[a,b,c] = ta.bb(...)`` / ``ta.macd(...)`` to per-series stores."""
        elts = list(node.target.elts)
        names: list[str] = []
        for el in elts:
            if not isinstance(el, ast.Name):
                return ""
            pine_name = el.id
            names.append(pine_name)
            if pine_name in self._MODULE_SHADOW_IDENTS:
                self._protect_module_shadow(pine_name)
            if not self.in_function:
                # Script-level UDF shadow: ``[pvsraVolume, ...] = pvsraVolume(...)``
                # must store under ``pvsraVolume__loc`` so the call still binds to
                # the def (Python would otherwise treat the name as a local None).
                if pine_name in self.user_funcs:
                    loc = f"{self._safe_ident(pine_name)}__loc"
                    self.ident_map[pine_name] = loc
                    self.object_mode = True
                    self.arrays.discard(f"{pine_name}_arr")
                    self.arrays.discard(f"{loc}_arr")
                else:
                    self.arrays.add(f"{pine_name}_arr")
            else:
                self.local_vars.add(pine_name)
                if pine_name in self.user_funcs and pine_name not in self.ident_map:
                    self.ident_map[pine_name] = f"{self._safe_ident(pine_name)}__loc"

        def _target_py(name: str) -> str:
            """Python store id for an unpack target (UDF-shadow → ``name__loc``)."""
            mapped = self.ident_map.get(name)
            if mapped and mapped.endswith(("__loc", "__p")):
                return mapped
            if self.in_function:
                return self._py_ident(name)
            return name

        def _store_numeric(name: str, expr: str) -> str:
            py = _target_py(name)
            if self.in_function:
                # Locals used as TA sources: keep as bar scalar (materialize does the rest)
                return f"{py} = {expr}"
            # UDF shadow → scalar local (never rebind the function / never *_arr under fn name)
            if py != name and py.endswith("__loc"):
                self.object_mode = True
                self.scalar_vars.add(py)
                self.arrays.discard(f"{name}_arr")
                self.arrays.discard(f"{py}_arr")
                return f"{py} = {expr}"
            # Multi-return may include strings (shape names) — object series
            if self._looks_like_string_expr(expr):
                self.object_mode = True
                self.string_series.add(name)
                arr_n = self._series_arr_name(name)
                self.arrays.add(arr_n)
                return f"{arr_n}[__bar_idx] = {expr}"
            # Keep njit-friendly bare stores in numeric mode; object mode uses safe_float
            if self.object_mode:
                return f"{py}_arr[__bar_idx] = safe_float({expr})"
            return f"{py}_arr[__bar_idx] = {expr}"

        def _store_kept(name: str, expr: str, kind: str) -> str:
            """UDT / string / sequence tuple element: keep the value, no safe_float."""
            self.object_mode = True
            py = _target_py(name)
            if self.in_function:
                self.local_vars.add(name)
                if kind == "udt":
                    self._note_udt_var(name)
                elif kind == "string":
                    self.string_scalars.add(name)
                else:
                    self.local_sequence_vars.add(name)
                return f"{py} = {expr}"
            if kind == "seq":
                return _store_sequence(name, expr)
            if kind == "string":
                self.string_series.add(name)
            else:
                self._note_udt_var(name)
            arr_n = self._series_arr_name(name)
            self.arrays.add(arr_n)
            return f"{arr_n}[__bar_idx] = {expr}"

        def _store_sequence(name: str, expr: str) -> str:
            """Array/list handle → scalar (or UDF local), never float64 series."""
            self.object_mode = True
            py = _target_py(name)
            if self.in_function:
                self.local_vars.add(name)
                self.local_sequence_vars.add(name)
                return f"{py} = {expr}"
            self.scalar_vars.add(py)
            self.arrays.discard(f"{name}_arr")
            self.arrays.discard(f"{py}_arr")
            return f"{py} = {expr}"

        def _elem_expr(i: int, *, plain: bool = False) -> str:
            if plain:
                # Proven numeric-tuple UDF: arity is static, so index directly.
                # The isinstance()/len() guard is what pushes Numba off nopython
                # (it cannot narrow an arbitrary tuple/list test), so it is only
                # emitted when the arity is *not* statically known.
                return f"__tup[{i}]"
            return (
                f"(__tup[{i}] if isinstance(__tup, (tuple, list)) "
                f"and len(__tup) > {i} else "
                f"(__tup if {i} == 0 and not isinstance(__tup, (tuple, list)) "
                f"else np.nan))"
            )

        def _unpack_call(call_code: str, *, as_sequence: bool, plain: bool = False) -> str:
            lines = [f"__tup = {call_code}"]
            store = _store_sequence if as_sequence else _store_numeric
            for i, name in enumerate(names):
                lines.append(store(name, _elem_expr(i, plain=plain)))
            return "\n".join(lines)

        # Prefer structured multi-return for known multi-value TA
        if isinstance(node.value, ast.Call):
            func = node.value.func
            if isinstance(func, ast.Specialize):
                func = func.value
            # request.security(sym, tf, [close, low, high]) — same-symbol unpack
            is_sec = False
            if isinstance(func, ast.Name) and func.id in ("security",):
                is_sec = True
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "request"
                and func.attr in ("security", "security_lower_tf", "seed")
            ):
                is_sec = True
            if is_sec:
                # expression is 3rd positional (or named `expression`)
                expr_node = None
                pos = []
                for raw in node.value.args or []:
                    if hasattr(raw, "name") and getattr(raw, "name", None):
                        if str(raw.name) in ("expression", "expr"):
                            expr_node = raw.value
                    else:
                        pos.append(raw.value if hasattr(raw, "value") else raw)
                if expr_node is None and len(pos) >= 3:
                    expr_node = pos[2]
                # ``ticker.heikinashi(...)`` — rewrite simple OHLCV elts to HA series
                sym_node = pos[0] if pos else None
                use_ha = self._ast_is_heikinashi_ticker(sym_node)
                # Foreign ticker unpack must not invent chart OHLCV (UPVOL / NOT_THE_CHART).
                if not use_ha and self._security_unpack_symbol_is_foreign(sym_node):
                    lines = []
                    for name in names:
                        lines.append(_store_numeric(name, "np.nan"))
                    return "\n".join(lines) if lines else ""
                if use_ha:
                    self._ensure_heikinashi_arrays()
                if isinstance(expr_node, ast.Tuple):
                    lines = []
                    for name, el in zip(names, expr_node.elts, strict=False):
                        if self._ast_expr_is_sequence(el):
                            lines.append(_store_sequence(name, self.visit(el)))
                        else:
                            rhs = self.visit(el)
                            if use_ha:
                                rhs = self._map_ohlcv_expr_to_heikinashi(rhs)
                            lines.append(_store_numeric(name, rhs))
                    return "\n".join(lines) if lines else ""
                # Multi-target from a UDF / complex expression:
                # ``[a, b] = request.security(..., calculateMonthlyChanges())``.
                # Visiting the UDF would run it on the *chart* series and invent
                # empty-matrix 0s (seasonality months-used). Match visit_Call:
                # complex security expressions emit na. UDT handles passthrough.
                if expr_node is not None and len(names) > 1:
                    self.object_mode = True
                    if self._security_expr_is_udt(node.value, ""):
                        call_code = (self.visit(expr_node) or "").strip()
                        if not call_code:
                            lines = []
                            for name in names:
                                lines.append(_store_sequence(name, "None"))
                            return "\n".join(lines)
                        as_seq = self._call_returns_sequence(expr_node)
                        return _unpack_call(call_code, as_sequence=as_seq)
                    # Sequence/matrix handles (not float64 series) so later
                    # ``for [i, row] in m`` / ``m.rows()`` see na, not a nan series.
                    lines = []
                    for name in names:
                        lines.append(_store_sequence(name, "None"))
                    return "\n".join(lines) if lines else ""
                # Single-target / non-tuple expression: assign first name only
                if expr_node is not None and names:
                    if self._ast_expr_is_sequence(expr_node) or self._call_returns_sequence(expr_node):
                        return _store_sequence(names[0], self.visit(expr_node))
                    return _store_numeric(names[0], self.visit(expr_node))

            call_code = (self.visit(node.value) or "").strip()
            # Empty RHS: imported lib stubs (console.init, …) emit no code.
            # Never leave ``__tup = `` / ``x = `` — that is invalid Python.
            if not call_code:
                self.object_mode = True
                if len(names) > 1:
                    # Scalar handles (console table/log), not float series
                    lines = []
                    for name in names:
                        py = _target_py(name)
                        if not self.in_function:
                            self.scalar_vars.add(py)
                            self.arrays.discard(f"{name}_arr")
                            self.arrays.discard(f"{py}_arr")
                            lines.append(f"{py} = None")
                        else:
                            lines.append(f"{py} = None")
                    return "\n".join(lines)
                if names:
                    name = names[0]
                    py = _target_py(name)
                    if not self.in_function:
                        self.scalar_vars.add(py)
                        self.arrays.discard(f"{name}_arr")
                        self.arrays.discard(f"{py}_arr")
                        return f"{py} = None"
                    return f"{py} = None"
                return ""
            # Multi-return forms emit a temp unpack.
            # IMPORTANT: do NOT match bare "(" alone — nearly every parenthesized
            # numeric expr starts with "(" and would store a sequence into float.
            known_multi = call_code.startswith(
                (
                    "numba_bb(",
                    "numba_bb_inc(",
                    "numba_kc(",
                    "numba_kc_inc(",
                    "numba_macd(",
                    "numba_macd_inc(",
                    "numba_dmi(",
                    "numba_dmi_inc(",
                    "numba_supertrend(",
                    "numba_supertrend_inc(",
                    "numba_stochrsi(",
                    "numba_stochrsi_inc(",
                    "numba_aroon(",
                    "numba_aroon_up_down(",
                    "numba_vwap_bands_inc(",
                )
            )
            # Explicit multi-value stubs like "(0.0, 0.0, 25.0)" only
            stub_multi = (
                call_code.startswith("(")
                and call_code.rstrip().endswith(")")
                and "," in call_code
                and re.fullmatch(
                    r"\([^()]*\)",
                    call_code.strip(),
                )
                is not None
            )
            # console.init → ``(None, None)`` matches stub_multi shape but must be
            # scalar handles, not float64 series stores.
            none_stub = bool(re.fullmatch(r"\(None(\s*,\s*None)*\s*,?\)", call_code.strip()))
            if known_multi or (stub_multi and not none_stub):
                return _unpack_call(call_code, as_sequence=False)

            # Multi-target from UDF / unknown call: may return a tuple at runtime.
            # Sequence-returning UDFs (arrays) → scalar handles; numeric multi-return
            # → float series. Imported lib multi-return (console.init) → scalars.
            if len(names) > 1:
                uf_name = None
                is_import_method = False
                if isinstance(node.value, ast.Call):
                    f = node.value.func
                    if isinstance(f, ast.Specialize):
                        f = f.value
                    if isinstance(f, ast.Name):
                        uf_name = f.id
                    elif isinstance(f, ast.Attribute):
                        uf_name = f.attr
                        if isinstance(f.value, ast.Name) and (
                            f.value.id in getattr(self, "import_aliases", set()) or f.value.id in _NS
                        ):
                            is_import_method = True
                # A numeric/mixed tuple return (``f() => [a + 1.0, b + 2.0]``)
                # is also marked ``func_returns_sequence`` so a *single-target*
                # ``a = f()`` keeps the tuple as a handle. That marker must not
                # also demote the multi-unpack ``[u, w] = f()`` to object mode:
                # those values are plain floats and belong on float series.
                numeric_tuple_udf = bool(
                    uf_name
                    and uf_name in getattr(self, "func_returns_tuple", set())
                    and uf_name not in self.func_returns_string
                    and uf_name not in getattr(self, "func_returns_udt", set())
                    and not is_import_method
                )
                kinds = getattr(self, "func_tuple_kinds", {}).get(uf_name) if uf_name else None
                if kinds and any(k != "num" for k in kinds):
                    # [udt, udt, string] = f() must not safe_float the objects away.
                    lines = [f"__tup = {call_code}"]
                    for i, name in enumerate(names):
                        kind = kinds[i] if i < len(kinds) else "num"
                        expr = _elem_expr(i)
                        if kind == "num":
                            lines.append(_store_numeric(name, expr))
                        else:
                            lines.append(_store_kept(name, expr, kind))
                    return "\n".join(lines)
                numeric_udf = bool(uf_name and uf_name in getattr(self, "func_returns_numeric", set()))
                if not numeric_udf and not numeric_tuple_udf:
                    self.object_mode = True
                seq_udf = bool(uf_name and uf_name in self.func_returns_sequence) or (
                    self._call_returns_sequence(node.value)
                )
                # Numeric tuple UDFs are sequence-marked for ``a = f()`` but
                # multi-unpack must stay on float series (``[p, q] = f()``).
                if uf_name and uf_name in getattr(self, "func_returns_tuple", set()):
                    seq_udf = False
                as_sequence = (seq_udf or is_import_method or none_stub) and not numeric_tuple_udf
                return _unpack_call(call_code, as_sequence=as_sequence, plain=numeric_tuple_udf)

            # Single-target call
            if names:
                if self._call_returns_sequence(node.value):
                    return _store_sequence(names[0], call_code)
                return _store_numeric(names[0], call_code)
            return ""

        # Fallback: visit RHS once if it is a simple tuple literal
        if isinstance(node.value, ast.Tuple):
            lines = []
            for name, el in zip(names, node.value.elts, strict=False):
                if self._ast_expr_is_sequence(el):
                    lines.append(_store_sequence(name, self.visit(el)))
                else:
                    lines.append(_store_numeric(name, self.visit(el)))
            return "\n".join(lines)

        # Switch / if / other expression RHS: unpack the visited value.
        # Returning "" dropped ``[a, b, c] = switch …`` and left names unbound.
        # Statement-form if/switch cannot be ``__tup = if …`` — assign __tup
        # inside each branch, then unpack.
        if isinstance(node.value, ast.If):
            self.object_mode = True
            block = self._emit_if_assign("__tup", node.value)
            return "\n".join([block] + [_store_numeric(n, _elem_expr(i)) for i, n in enumerate(names)])
        rhs = (self.visit(node.value) or "").strip()
        if rhs and (rhs.lstrip().startswith("if ") or "\n" in rhs):
            self.object_mode = True
            return "\n".join(
                [rhs, "__tup = locals().get('__tup', np.nan)"]
                + [_store_numeric(n, _elem_expr(i)) for i, n in enumerate(names)]
            )
        if rhs and len(names) > 1:
            self.object_mode = True
            return _unpack_call(rhs, as_sequence=False)
        if rhs and names:
            return _store_numeric(names[0], rhs)
        return ""

    def _looks_like_udt_ctor(self, node) -> bool:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "new":
                return self._library_type_name(node.func.value) is not None
        return False

    def _looks_like_udt_copy(self, node) -> bool:
        """Type.copy(inst) / inst.copy() — UDT handle, never float series."""
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            return False
        if node.func.attr != "copy":
            return False
        if isinstance(node.func.value, ast.Name):
            return node.func.value.id in self.udt_types or node.func.value.id in self.udt_vars
        return False

    def _is_map_new(self, node) -> bool:
        # map.new<...>() / Specialize(map.new, ...)() / Specialize wrapping Call
        if isinstance(node, ast.Specialize):
            return self._is_map_new(node.value)
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Specialize):
                f = f.value
            if isinstance(f, ast.Attribute) and f.attr == "new":
                if isinstance(f.value, ast.Name) and f.value.id == "map":
                    return True
        return False

    @staticmethod
    def _is_typed_map(type_node) -> bool:
        """True for ``map<K, V>`` / bare ``map`` type annotations."""
        if type_node is None:
            return False
        if isinstance(type_node, ast.Specialize):
            inner = type_node.value
            return isinstance(inner, ast.Name) and inner.id == "map"
        return isinstance(type_node, ast.Name) and type_node.id == "map"

    @staticmethod
    def _is_typed_matrix_or_array(type_node) -> bool:
        """True for ``matrix`` / ``array`` / ``matrix<float>`` type annotations."""
        if type_node is None:
            return False
        node = type_node
        if isinstance(node, ast.Specialize):
            node = node.value
        if isinstance(node, ast.Name):
            return node.id in ("matrix", "array")
        if isinstance(node, ast.Attribute):
            return node.attr in ("matrix", "array")
        return False

    def _receiver_is_map(self, recv) -> bool:
        if not isinstance(recv, ast.Name):
            return False
        name = recv.id
        mapped = self.ident_map.get(name, name)
        return name in self.map_vars or mapped in self.map_vars

    @staticmethod
    def _map_get_key_is_non_index(node: ast.Call) -> bool:
        """``m.get("close", 0.0)`` — a string key is never an array/matrix index."""
        if not node.args:
            return False
        raw = node.args[0]
        key = raw.value if hasattr(raw, "value") else raw
        return isinstance(key, ast.Constant) and isinstance(getattr(key, "value", None), str)

    def _call_is_map_method(self, func, node: ast.Call) -> bool:
        """Prefer map.* when the receiver is a tracked map or ``.get`` has a string key."""
        if self._receiver_is_map(func.value):
            return True
        return func.attr == "get" and self._map_get_key_is_non_index(node)

    def visit_ReAssign(self, node: ast.ReAssign):
        if isinstance(node.target, ast.Attribute):
            self.object_mode = True
            obj = self.visit(node.target.value)
            if isinstance(node.value, ast.If):
                tern = self._try_if_as_ternary(node.value)
                if tern is not None:
                    return f"udt_set_field({obj}, {node.target.attr!r}, {tern})"
                # Multi-stmt if → assign via temp then udt_set_field is hard;
                # fall back to direct dict write only when obj is a plain name.
                target = f"{obj}[{node.target.attr!r}]"
                return self._emit_if_assign(target, node.value)
            val = self.visit(node.value)
            # UDT field write: p.x := 1 (na-safe for nested handles)
            return f"udt_set_field({obj}, {node.target.attr!r}, {val})"
        if isinstance(node.target, ast.Name):
            name = node.target.id
            if self._ast_is_numeric(getattr(node, "value", None)):
                self.numeric_locals.add(name)
            else:
                self.numeric_locals.discard(name)
        # Series locals must write through their persistent array
        if self.in_function and isinstance(node.target, ast.Name) and node.target.id in self.series_locals:
            sl_arr = self._series_local_arr(node.target.id)
            if isinstance(node.value, ast.If):
                tern = self._try_if_as_ternary(node.value)
                target = f"{sl_arr}[__bar_idx]"
                if tern is not None:
                    return f"{target} = {tern}"
                return self._emit_if_assign(target, node.value)
            val = self._dmi_as_scalar(self.visit(node.value))
            # line/label/box / UDT / tuple / color-hex into series-local → object dtype
            if val and (
                "__drawings" in val
                or val.startswith("{")
                or "'kind':" in val
                or '"kind":' in val
                or self._val_looks_like_udt_dict(val)
                or self._call_returns_udt(node.value)
                or (hasattr(self, "_rhs_is_sequence") and self._rhs_is_sequence(node.value, val))
                or self._is_stringy_value(node.value)
                or self._looks_like_string_expr(val)
            ):
                self.object_mode = True
                if not hasattr(self, "object_series_locals"):
                    self.object_series_locals = set()
                self.object_series_locals.add(node.target.id)
            return f"{sl_arr}[__bar_idx] = {val}"
        if self.in_function and isinstance(node.target, ast.Name):
            self.local_vars.add(node.target.id)
            py = self._py_ident(node.target.id)
            if isinstance(node.value, (ast.ForTo, ast.ForIn, ast.While)):
                return self._emit_loop_assign(py, node.value)
            if isinstance(node.value, ast.If):
                tern = self._try_if_as_ternary(node.value)
                if tern is not None:
                    return f"{py} = {self._dmi_as_scalar(tern)}"
                return self._emit_if_assign(py, node.value)
            val = self._dmi_as_scalar(self.visit(node.value))
            return f"{py} = {val}"
        # Script-level: drawing/table handle must not setitem float64 series
        # (var table t = na; t := table.new(...) was t_arr[i] = dict → float(dict)).
        if isinstance(node.target, ast.Name):
            name = node.target.id
            if name in self._MODULE_SHADOW_IDENTS:
                name = self._protect_module_shadow(name)
            if isinstance(node.value, (ast.ForTo, ast.ForIn, ast.While)):
                if name in self.scalar_vars or name in self.map_vars:
                    return self._emit_loop_assign(name, node.value)
                self.arrays.add(f"{name}_arr")
                return self._emit_loop_assign(f"{name}_arr[__bar_idx]", node.value)
            if isinstance(node.value, ast.If):
                tern = self._try_if_as_ternary(node.value)
                if tern is not None:
                    val = tern
                else:
                    target_store = f"{name}_arr[__bar_idx]"
                    self.arrays.add(f"{name}_arr")
                    return self._emit_if_assign(target_store, node.value)
            else:
                val = self.visit(node.value)
            val = self._dmi_as_scalar(val)
            if (
                name in self.scalar_vars
                or name in self.map_vars
                or self._is_drawing_new(node.value)
                or self._looks_like_drawing_handle_expr(val)
            ):
                self.object_mode = True
                self.scalar_vars.add(name)
                self.arrays.discard(f"{name}_arr")
                return f"{name} = {val}"
            if name in self.string_series or name in self.udt_vars:
                self.object_mode = True
                self.arrays.add(f"{name}_arr")
                return f"{name}_arr[__bar_idx] = {val}"
            # UDT reference reassign: pivot2 := pivot1 (share / rebind handle)
            if isinstance(node.value, ast.Name) and node.value.id in self.udt_vars:
                self.object_mode = True
                self._note_udt_var(name, self.udt_var_types.get(node.value.id))
                self.arrays.add(f"{name}_arr")
                return f"{name}_arr[__bar_idx] = {val}"
            if (
                self._looks_like_object_handle_expr(val)
                or self._val_looks_like_udt_dict(val)
                or self._call_returns_udt(node.value)
                or self._looks_like_udt_ctor(node.value)
            ):
                self.object_mode = True
                self._note_udt_var(name, self._infer_udt_type(node.value))
                self.arrays.add(f"{name}_arr")
                return f"{name}_arr[__bar_idx] = {val}"
            # Tuple / sequence handle: never write a Python tuple into float64.
            if hasattr(self, "_rhs_is_sequence") and self._rhs_is_sequence(node.value, val):
                self.object_mode = True
                if name in self.scalar_vars or name in self.map_vars:
                    return f"{name} = {val}"
                if f"{name}_arr" in self.arrays:
                    # Existing series (``var z = 0.0`` then ``z := [1, 2]``)
                    return f"{name}_arr[__bar_idx] = safe_float({val})"
                self.scalar_vars.add(name)
                self.arrays.discard(f"{name}_arr")
                return f"{name} = {val}"
            # Default series reassign
            if f"{name}_arr" in self.arrays or name not in self.scalar_vars:
                self.arrays.add(f"{name}_arr")
                store_val = val
                if not self._is_safe_numeric_expr(val):
                    self.object_mode = True
                    store_val = f"safe_float({val})"
                elif self._looks_like_sequence_expr(val) or self._val_looks_like_udt_dict(val):
                    self.object_mode = True
                    store_val = f"safe_float({val})"
                return f"{name}_arr[__bar_idx] = {store_val}"
            return f"{name} = {val}"
        target = self.visit(node.target)
        val = self.visit(node.value)
        return f"{target} = {val}"

    def visit_AugAssign(self, node: ast.AugAssign):
        """Pine ``a += x`` / ``b -= y`` (common in switch arms / loops)."""
        op = node.op
        if isinstance(op, ast.Add):
            op_s = "+"
        elif isinstance(op, ast.Sub):
            op_s = "-"
        elif isinstance(op, ast.Mult):
            op_s = "*"
        elif isinstance(op, ast.Div):
            op_s = "/"
        elif isinstance(op, ast.Mod):
            op_s = "%"
        else:
            op_s = "+"
        val = self.visit(node.value)
        if isinstance(node.target, ast.Name):
            name = node.target.id
            if self.in_function:
                self.local_vars.add(name)
                if name in self.series_locals:
                    base = f"{self._series_local_arr(name)}[__bar_idx]"
                    return f"{base} = (({base}) {op_s} ({val}))"
                py = self._py_ident(name)
                return f"{py} = (({py}) {op_s} ({val}))"
            if name in self._MODULE_SHADOW_IDENTS:
                name = self._protect_module_shadow(name)
            if name in self.scalar_vars or name in self.map_vars:
                return f"{name} = (({name}) {op_s} ({val}))"
            # Script-level series
            self.arrays.add(f"{name}_arr")
            base = f"{name}_arr[__bar_idx]"
            return f"{base} = (({base}) {op_s} ({val}))"
        if isinstance(node.target, ast.Attribute):
            self.object_mode = True
            obj = self.visit(node.target.value)
            key = node.target.attr
            # Single-eval of *obj* (may contain walrus binds) then na-safe RMW.
            return (
                f"(lambda __o: udt_set_field(__o, {key!r}, "
                f"((__o.get({key!r}, np.nan) if isinstance(__o, dict) else np.nan) "
                f"{op_s} ({val}))))({obj})"
            )
        target = self.visit(node.target)
        return f"{target} = (({target}) {op_s} ({val}))"

    def visit_Name(self, node: ast.Name):
        if self.in_function and node.id in self.local_vars:
            py = self._py_ident(node.id)
            # Series-style UDF params are full arrays indexed by current bar
            if node.id in self.series_params:
                return f"{py}[__bar_idx]"
            # Series locals: persistent state array (mangled away from chart OHLCV)
            if node.id in self.series_locals:
                return f"{self._series_local_arr(node.id)}[__bar_idx]"
            return py
        # Script-level (or free) rebinding of a UDF: ``sar = sar(...)`` then
        # ``sar > close`` must read ``sar__loc``, not the function object.
        # Call sites still use ``func.id`` directly (not visit_Name).
        if node.id in self.ident_map:
            mapped = self.ident_map[node.id]
            if mapped.endswith(("__loc", "__p", "__hdl")):
                if mapped in self.scalar_vars or mapped in self.map_vars:
                    return mapped
                if f"{mapped}_arr" in self.arrays:
                    return f"{mapped}_arr[__bar_idx]"
                if not self.in_function:
                    return mapped
        # Script-level scalars used inside a UDF must be free params (module-level
        # functions cannot close over execute_script locals).
        if self.in_function and node.id in (self.map_vars | self.scalar_vars):
            self._free_scalars_current.add(node.id)
            return self._py_ident(node.id) if node.id in self.ident_map else node.id
        if node.id in self.map_vars or node.id in self.scalar_vars:
            return self._py_ident(node.id) if node.id in self.ident_map else node.id
        # User-defined series always win over built-in bare names. Pine allows
        # ``ad = ta.cum(...)`` / ``tr = …``; without this check, visit_Name would
        # re-emit the builtin formula at every load site (plot(ad) silently wrong).
        # Exception: bare v3 ``tickerid`` / ``ticker`` are chart identity stubs
        # (not series) — even if a prior scan allocated ``tickerid_arr``.
        if node.id in ("tickerid", "ticker") and node.id not in self.ident_map:
            self.object_mode = True
            return repr("SYMBOL")
        _arr_name = f"{node.id}_arr"
        if _arr_name in self.arrays:
            return f"{_arr_name}[__bar_idx]"
        # Host-supplied per-bar columns: the host passes a float64 array named
        # ``<name>_arr`` and the script reads ``name[__bar_idx]``. Recording the
        # name here is what adds it to the generated execute signature. This
        # must sit after user-defined arrays/scalars (so a script that shadows
        # the name keeps its own series) but before the in-UDF free-scalar
        # fallthrough (so UDFs see a series array, not a bare scalar).
        if node.id in HOST_COLUMN_NAMES:
            self.host_columns.add(node.id)
            return f"{_arr_name}[__bar_idx]"
        # Built-in series / scalars (never allocate bare *_arr unless user-defined)
        if node.id == "tr":
            return "numba_tr(high_arr, low_arr, close_arr, __bar_idx)"
        if node.id == "obv":
            st = self._alloc_fixed_state("obv", 2)
            return f"numba_obv_inc(close_arr, vol_arr, __bar_idx, {st})"
        if node.id == "pvt":
            # Price Volume Trend: cum((close-close[1])/close[1] * volume)
            st = self._alloc_fixed_state("pvt", 2)
            return f"numba_pvt_inc(close_arr, vol_arr, __bar_idx, {st})"
        if node.id in ("accdist", "ad", "accumulation_distribution"):
            # Cumulative Chaikin A/D (matches interpret ``_accdist`` / reference ta.accdist).
            st = self._alloc_fixed_state("ad", 2)
            return f"numba_accdist_inc(high_arr, low_arr, close_arr, vol_arr, __bar_idx, {st})"
        if node.id == "na":
            return "np.nan"
        if node.id == "color":
            self.object_mode = True
            return repr("#000000")
        if node.id in ("open", "high", "low", "close", "Open", "High", "Low", "Close"):
            return f"{node.id.lower()}_arr[__bar_idx]"
        if node.id in ("volume", "Volume"):
            return "vol_arr[__bar_idx]"
        if node.id == "hl2":
            return "((high_arr[__bar_idx] + low_arr[__bar_idx]) * 0.5)"
        if node.id == "hlc3":
            return "((high_arr[__bar_idx] + low_arr[__bar_idx] + close_arr[__bar_idx]) / 3.0)"
        if node.id == "ohlc4":
            return "((open_arr[__bar_idx] + high_arr[__bar_idx] + low_arr[__bar_idx] + close_arr[__bar_idx]) / 4.0)"
        if node.id == "hlcc4":
            # (high + low + close + close) / 4
            return "((high_arr[__bar_idx] + low_arr[__bar_idx] + close_arr[__bar_idx] + close_arr[__bar_idx]) / 4.0)"
        if node.id == "bar_index":
            return "__bar_idx"
        # v1-v3: bare `n` is bar_index unless the script defines its own `n`
        if node.id == "n" and (
            "n_arr" not in self.arrays
            and "n" not in self.local_vars
            and "n" not in self.param_names
            and "n" not in self.scalar_vars
            and "n" not in self.series_params
            and "n" not in self.series_locals
        ):
            return "__bar_idx"
        # Built-in time series / calendar (host ``time_arr``; synthetic when omitted)
        if node.id == "last_bar_index":
            return "(n_bars - 1)"
        if node.id == "last_bar_time":
            return "time_arr[n_bars - 1]"
        if node.id == "time":
            return "time_arr[__bar_idx]"
        if node.id == "time_close":
            return self._use_time_close()
        if node.id == "timenow":
            return "time_arr[n_bars - 1]"
        if node.id in ("PI", "pi"):
            return "np.pi"
        if node.id == "max_bars_back":
            return "n_bars"
        if node.id == "tz":
            self.object_mode = True
            return repr("UTC")
        # Bare color names (green, red, …) — not series arrays
        if node.id in _COLOR_NAMES:
            self.object_mode = True
            cname = "gray" if node.id == "grey" else node.id
            return repr(self._color_const(cname))
        # Bare linestyle / plot style identifiers (linestyle=dotted)
        if node.id in _LINESTYLE_NAMES:
            self.object_mode = True
            return repr(node.id)
        # syminfo_* / timeframe_* flattened scalars (legacy / import style)
        if node.id.startswith("syminfo_"):
            attr = node.id[len("syminfo_") :]
            ident = self._syminfo_compile_expr(attr)
            if ident is not None:
                return ident
            return "np.nan"
        if node.id.startswith("timeframe_"):
            attr = node.id[len("timeframe_") :]
            ident = self._timeframe_compile_expr(attr)
            if ident is not None:
                return ident
            self.object_mode = True
            return repr(attr)
        if node.id in (
            "year",
            "month",
            "dayofmonth",
            "dayofweek",
            "hour",
            "minute",
            "second",
        ):
            # Derive from bar open time (parity with interpret LazyCalendarContext).
            _cal_idx = {
                "year": 0,
                "month": 1,
                "dayofmonth": 2,
                "hour": 3,
                "minute": 4,
                "second": 5,
                "dayofweek": 6,
            }
            return f"numba_utc_parts(time_arr[__bar_idx])[{_cal_idx[node.id]}]"
        if node.id in ("true", "True"):
            return "True"
        if node.id in ("false", "False"):
            return "False"
        if node.id in self.udt_types:
            return node.id  # type name for .new
        # User series win over namespace tokens (e.g. `barcolor = …` then barcolor(...))
        if node.id in self.udt_vars or node.id in self.string_series:
            return f"{node.id}_arr[__bar_idx]"
        # Built-in namespaces / type names as values — string/None stubs.
        # Never emit the bare identifier (``line`` is not defined in Python).
        # User vars that *shadow* a namespace are handled earlier via scalar_vars /
        # map_vars (and must become free params for module-scope UDFs).
        if node.id in _NS and node.id not in (self.map_vars | self.scalar_vars):
            self.object_mode = True
            return repr(node.id)
        if node.id in _STUB_NS and node.id not in (self.map_vars | self.scalar_vars):
            self.object_mode = True
            return "None"
        if (
            node.id in _BARE_TYPE_NAMES
            and node.id not in (self.map_vars | self.scalar_vars | self.local_vars)
            and f"{node.id}_arr" not in self.arrays
        ):
            self.object_mode = True
            return repr(node.id)
        # Inside UDF: free outer vars → bare name (scalar free param) *before*
        # treating script-level ``*_arr`` as series. Otherwise ``mult = input.float``
        # (allocates mult_arr) forces ``mult_arr[__bar_idx]`` inside the UDF and
        # mis-orders free_series ahead of free_scalars / __ema*_st.
        if self.in_function and node.id not in self.local_vars:
            if node.id in self.series_params or node.id in self.series_locals:
                py = self._py_ident(node.id)
                return (
                    f"{self._series_local_arr(node.id)}[__bar_idx]"
                    if node.id in self.series_locals
                    else f"{py}[__bar_idx]"
                )
            # History in this UDF → series free param (handled via free_series *_arr)
            if node.id in getattr(self, "history_names_current", set()):
                # Will land in free_series as {name}_arr via body scan
                return f"{node.id}_arr[__bar_idx]"
            # Bare free → scalar free param (mult, colBull, settings, …)
            self._free_scalars_current.add(node.id)
            return self._py_ident(node.id)
        if node.id in self.loop_counters:
            return self._py_ident(node.id)
        if f"{node.id}_arr" in self.arrays and node.id not in self.scalar_vars:
            return f"{node.id}_arr[__bar_idx]"
        if node.id in self.import_aliases:
            # Library namespace as value — Pine na (never Python None)
            self.object_mode = True
            return "np.nan"
        # (``_NS`` pure tokens already returned earlier; user shadows use scalar path)
        # UDF names used as values (rare) — not series
        if node.id in self.user_funcs:
            return node.id
        return f"{node.id}_arr[__bar_idx]"

    def visit_Attribute(self, node: ast.Attribute):
        # input.integer / input.float / input.bool / input.source are metadata
        # tokens for ``input(..., type=...)``. They must not fall through to the
        # generic UDT/object-field path (which forced object mode). Stringy
        # input tokens still need object mode for their string/color values.
        if isinstance(node.value, ast.Name) and node.value.id == "input":
            if node.attr in self._NUMERIC_INPUT_ATTRS:
                return repr(node.attr)
            self.object_mode = True
            return repr(node.attr)
        # color.red etc.
        if isinstance(node.value, ast.Name) and node.value.id == "ta":
            # Bare series-style TA attrs (no Call) — always emit a call expr, never
            # the dead identifier ``ta_vwap`` / ``ta_obv`` / ``ta_tr``.
            if node.attr == "tr":
                return "numba_tr(high_arr, low_arr, close_arr, __bar_idx)"
            if node.attr == "obv":
                st = self._alloc_fixed_state("obv", 2)
                return f"numba_obv_inc(close_arr, vol_arr, __bar_idx, {st})"
            if node.attr == "ao":
                return "numba_ao(high_arr, low_arr, 5, 34, __bar_idx)"
            if node.attr == "vwap":
                st = self._alloc_fixed_state("vwap", 3)
                return f"numba_vwap_inc(close_arr, vol_arr, __bar_idx, {st})"
            if node.attr in {"accdist", "ad"}:
                # Cumulative A/D line (not single-bar CLV*vol).
                st = self._alloc_fixed_state("ad", 2)
                return f"numba_accdist_inc(high_arr, low_arr, close_arr, vol_arr, __bar_idx, {st})"
            if node.attr in ("pvt", "vpt"):
                st = self._alloc_fixed_state("pvt", 2)
                return f"numba_pvt_inc(close_arr, vol_arr, __bar_idx, {st})"
            if node.attr == "nvi":
                st = self._alloc_fixed_state("nvi", 4)
                return f"numba_nvi_inc(close_arr, vol_arr, __bar_idx, {st})"
            if node.attr == "pvi":
                st = self._alloc_fixed_state("pvi", 4)
                return f"numba_pvi_inc(close_arr, vol_arr, __bar_idx, {st})"
            if node.attr == "wad":
                return "numba_wad(high_arr, low_arr, close_arr, vol_arr, __bar_idx)"
            if node.attr == "iii":
                return "numba_iii(high_arr, low_arr, close_arr, __bar_idx)"
            if node.attr == "wvad":
                return "numba_wvad(high_arr, low_arr, close_arr, vol_arr, 20, __bar_idx)"
            # Method attrs used as Call targets (ta.sma → ta_sma) stay as identifiers.
            return f"ta_{node.attr}"
        if isinstance(node.value, ast.Name) and node.value.id == "color":
            return repr(self._color_const(node.attr))
        # alert.freq_once_per_bar_close / alert.freq_all
        if isinstance(node.value, ast.Name) and node.value.id == "alert":
            self.object_mode = True
            return repr(node.attr)
        # Must run before fallthrough (visit Name label → "label" then "label_style_x").
        if isinstance(node.value, ast.Name) and node.value.id in _STYLE_NS:
            if node.attr.startswith("style_"):
                return repr(node.attr)
        # math.pi / math.e / math.rphi / math.isfinite (bare) — predicates also in Call
        if isinstance(node.value, ast.Name) and node.value.id == "math":
            if node.attr == "pi":
                return "np.pi"
            if node.attr == "e":
                return "np.e"
            if node.attr in ("rphi", "phi"):
                # Golden-ratio conjugate: 2/(1+√5) ≈ 0.6180339887 (matches evaluator)
                return "(2.0 / (1.0 + np.sqrt(5.0)))"
            if node.attr == "isfinite":
                return "np.isfinite"
            if node.attr == "isnan":
                return "np.isnan"
            # leave method attrs for Call (math.abs → math_abs)
            return f"math_{node.attr}"
        # aggressor.buy / aggressor.sell — Nov 2026 int constants (1/2).
        if isinstance(node.value, ast.Name) and node.value.id == "aggressor":
            if node.attr == "buy":
                return "1"
            if node.attr == "sell":
                return "2"
        # barmerge.lookahead_on / gaps_off — bool constants for request.security
        if isinstance(node.value, ast.Name) and node.value.id == "barmerge":
            if node.attr in ("lookahead_on", "gaps_on"):
                return "True"
            if node.attr in ("lookahead_off", "gaps_off"):
                return "False"
            return "False"
        # label.all / line.all / box.all / table.all / polyline.all → drawing list
        if isinstance(node.value, ast.Name) and node.value.id in (
            "label",
            "line",
            "box",
            "table",
            "polyline",
            "linefill",
        ):
            if node.attr == "all":
                self.object_mode = True
                kind = node.value.id
                return f"[__d for __d in __drawings if isinstance(__d, dict) and __d.get('kind') == {kind!r}]"
            # bare style-ish attrs already handled via _STYLE_NS; leave rest
        # dayofweek.monday … dayofweek.sunday — integer constants (Reference Pine: Sunday=1 … Saturday=7)
        # Must run before fallthrough (visit Name dayofweek → "1" then "1_monday").
        if isinstance(node.value, ast.Name) and node.value.id == "dayofweek":
            m = {
                "sunday": "1",
                "monday": "2",
                "tuesday": "3",
                "wednesday": "4",
                "thursday": "5",
                "friday": "6",
                "saturday": "7",
            }
            return m.get(node.attr.lower(), "1")
        # month.january … month.december — integer constants (1..12)
        if isinstance(node.value, ast.Name) and node.value.id == "month":
            m = {
                "january": "1",
                "february": "2",
                "march": "3",
                "april": "4",
                "may": "5",
                "june": "6",
                "july": "7",
                "august": "8",
                "september": "9",
                "october": "10",
                "november": "11",
                "december": "12",
            }
            return m.get(node.attr.lower(), "1")
        # syminfo.* compile-time stubs
        if isinstance(node.value, ast.Name) and node.value.id == "syminfo":
            ident = self._syminfo_compile_expr(node.attr)
            if ident is not None:
                return ident
            # Missing fundamentals (target_price_*, employees, …) are na, not 0.
            return "np.nan"
        # timeframe.* — chart timeframe installed by the host at run time
        if isinstance(node.value, ast.Name) and node.value.id == "timeframe":
            if node.attr == "in_seconds":
                return "timeframe_in_seconds"
            ident = self._timeframe_compile_expr(node.attr)
            if ident is not None:
                return ident
            return repr(node.attr)
        if isinstance(node.value, ast.Name) and node.value.id == "chart":
            if node.attr in ("fg_color", "foreground_color"):
                return repr("#000000")
            if node.attr in ("bg_color", "background_color"):
                return repr("#FFFFFF")
            # Boolean chart mode flags (defaults match backend.runtime.Chart)
            if node.attr in (
                "is_heikinashi",
                "is_heikin_ashi",
                "is_renko",
                "is_kagi",
                "is_linebreak",
                "is_line_break",
                "is_pnf",
                "is_pointfigure",
                "is_point_figure",
                "is_range",
            ):
                return "False"
            if node.attr == "is_standard":
                return "True"
            # Viewport times track host/synthetic ``time_arr`` (same as bare ``time``).
            if node.attr == "left_visible_bar_time":
                return "time_arr[0]"
            if node.attr == "right_visible_bar_time":
                return "time_arr[n_bars - 1]"
            # Unknown chart.* → na-ish None, not a truthy qualified string
            return "None"
        # hline.style_solid / linestyle constants
        if isinstance(node.value, ast.Name) and node.value.id == "hline":
            styles = {
                "style_solid": "solid",
                "style_dashed": "dashed",
                "style_dotted": "dotted",
            }
            if node.attr in styles:
                return repr(styles[node.attr])
            return f"hline_{node.attr}"
        # dividends.future_amount / currency.TRY / earnings.* / splits.*
        if isinstance(node.value, ast.Name) and node.value.id in _STUB_NS:
            self.object_mode = True
            ns = node.value.id
            if ns in (
                "currency",
                "adjustment",
                "backadjustment",
                "settlement_as_close",
            ):
                return repr(node.attr)
            if node.attr in (
                "net",
                "gross",
                "estimate",
                "standardized",
                "numerator",
                "denominator",
            ):
                return repr(node.attr)
            return "0.0"
        # location.abovebar / shape.triangleup / size.small / position.* / etc.
        if isinstance(node.value, ast.Name) and node.value.id in _ENUM_NS:
            return repr(node.attr)
        # User enum members (``Dir.Up``), including hoisted forward refs.
        if isinstance(node.value, ast.Name) and node.value.id in self.enum_types:
            self.object_mode = True
            members = self.enum_types[node.value.id]
            raw = members.get(node.attr)
            if raw is None:
                return repr(node.attr)
            return self.visit(raw)
        # barstate.islast / isfirst / …
        if isinstance(node.value, ast.Name) and node.value.id == "barstate":
            return self._emit_barstate(node.attr)
        if isinstance(node.value, ast.Name) and node.value.id in self.udt_types:
            # Instance (incl. type-name shadow ``hz hz = hz.new(); hz.x``) → field.
            # Type-level attrs other than .new/.copy (Call) stub to na.
            nm = node.value.id
            if nm in self.local_vars or nm in self.udt_vars or nm in self.scalar_vars or nm in self.loop_counters:
                self.object_mode = True
                base = self.visit(node.value)
                return f"udt_get_field({base}, {node.attr!r})"
            return "np.nan"
        # strategy.* series/constants
        if isinstance(node.value, ast.Name) and node.value.id == "strategy":
            return self._emit_strategy_attr(node.attr)
        # strategy.oca.reduce / strategy.commission.percent
        if (
            isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "strategy"
        ):
            parent = node.value.attr
            if parent == "oca" and node.attr in ("none", "cancel", "reduce"):
                return repr(node.attr)
            if parent == "commission" and node.attr in (
                "percent",
                "cash_per_order",
                "cash_per_contract",
            ):
                return repr(node.attr)
            if parent == "direction" and node.attr in ("long", "short", "all"):
                return repr(node.attr)
            if parent == "opentrades" and node.attr == "capital_held":
                self.object_mode = True
                self.uses_strategy = True
                return "__strategy.capital_held"
            if parent == "closedtrades" and node.attr == "first_index":
                self.object_mode = True
                self.uses_strategy = True
                return "__strategy.closedtrades_first_index"

        val = self.visit(node.value)

        # UDT field read: p.x → p['x'] in object mode (na-safe: float/None → na).
        # Use a tuple bind so the name is bound *before* isinstance (walrus in the
        # true-branch of a ternary leaves __u unbound when the cond runs first).
        def _udt_field(base: str, attr: str) -> str:
            return f"udt_get_field({base}, {attr!r})"

        # Chained field reads (``udt_series.field.nested``) always re-wrap: the
        # parent visit already emitted a walrus bind, which must not fall through
        # to ``{val}_{attr}`` (invalid Python like ``...)[1])_price``).
        if "__u :=" in val or "isinstance(__u" in val or "udt_get_field(" in val:
            self.object_mode = True
            return _udt_field(val, node.attr)

        # Method/call result field access: ``vwapData.prev(0).vwap``
        # Must not become ``prev(vwapData, 0)_vwap`` (invalid Python).
        if isinstance(node.value, ast.Call):
            self.object_mode = True
            return _udt_field(val, node.attr)
        if (
            isinstance(val, str)
            and "(" in val
            and not self._is_safe_numeric_expr(val)
            and not val.startswith(("numba_", "safe_", "np.", "str(", "float(", "int(", "bool("))
            and re.search(r"\b[A-Za-z_][A-Za-z0-9_]*\s*\(", val)
        ):
            self.object_mode = True
            return _udt_field(val, node.attr)

        if self.object_mode or (isinstance(node.value, ast.Name) and node.value.id in self.udt_vars):
            self.object_mode = True
            # strip series indexing for type-ish access
            if val.endswith("[__bar_idx]"):
                # UDT series element may be na (nan) — never subscript a scalar
                return _udt_field(val, node.attr)
            if (
                val in self.map_vars
                or val in self.scalar_vars
                or val in self.loop_counters
                or (isinstance(node.value, ast.Name) and node.value.id in self.local_vars)
            ):
                return _udt_field(val, node.attr)
            # Other object handles (e.g. array.get returning UDT)
            if not self._is_safe_numeric_expr(val):
                return _udt_field(val, node.attr)
        orig_val = val
        if val.endswith("[__bar_idx]"):
            val = val[:-11]
        # Avoid dead identifiers like ``numba_sma_inc(..._st)_rma`` when an
        # Attribute is applied to a numba_* call result (should be a call).
        if val.startswith("numba_") and "(" in val:
            attr = node.attr
            if attr == "tr":
                return "numba_tr(high_arr, low_arr, close_arr, __bar_idx)"
            if attr == "obv":
                st = self._alloc_fixed_state("obv", 2)
                return f"numba_obv_inc(close_arr, vol_arr, __bar_idx, {st})"
            if attr == "vwap":
                st = self._alloc_fixed_state("vwap", 3)
                src = self._materialize_series_source(val)
                return f"numba_vwap_inc({src}, vol_arr, __bar_idx, {st})"
            if attr in ("max", "min"):
                src = self._materialize_series_source(val)
                nb = "numba_highest" if attr == "max" else "numba_lowest"
                return f"{nb}({src}, __bar_idx + 1, __bar_idx)"
            # Unknown attr on numba result → function call form, not val_attr
            return f"{attr}({val})"
        # Unknown member: UDT/object field, never a dead ``val_attr`` identifier
        # (``close.foo`` → close_arr_foo, ``bi.t`` → bi_t, ``currency.TRY``).
        self.object_mode = True
        return _udt_field(orig_val, node.attr)

    def _emit_barstate(self, attr: str) -> str:
        """barstate.* flags for compile path.

        ``isrealtime`` / ``isconfirmed`` / ``ishistory`` / ``isnew`` read the
        per-tick locals set by the object-mode loop (numeric keeps historical
        constants). ``islast`` stays last index; ``isnew`` is true on the first
        visit of a bar.
        """
        if attr in ("isfirst", "isfirstconfirmedhistory"):
            return "(__bar_idx == 0)"
        if attr == "islast":
            return "(__bar_idx == n_bars - 1)"
        if attr == "islastconfirmedhistory":
            return "((__bar_idx == n_bars - 1) and (not __isrealtime))"
        if attr == "ishistory":
            return "__ishistory"
        if attr == "isrealtime":
            return "__isrealtime"
        if attr == "isnew":
            return "__isnew"
        if attr == "isconfirmed":
            return "__isconfirmed"
        return "False"

    def _emit_array_or_matrix(self, func_name: str, args: list[str], kwargs: dict[str, str]) -> str:
        """Minimal array/matrix surface in object mode.

        Resolves keyword-only calls (``array.get(id=…, index=…)``) and guards
        short arg lists so transpile never raises IndexError.
        """
        ra = self._resolve_args

        if func_name == "array_new" or func_name.startswith("array_new_"):
            a = ra(
                args,
                kwargs,
                ("size", "initial_value"),
                aliases={"initial": "initial_value", "value": "initial_value"},
            )
            size = a[0] if a else (kwargs.get("size") or "0")
            # Drawing / table / string element arrays default to None cells, not NaN
            default_fill = (
                "None"
                if any(
                    t in func_name
                    for t in (
                        "line",
                        "label",
                        "box",
                        "table",
                        "string",
                        "color",
                        "polyline",
                    )
                )
                else "np.nan"
            )
            fill = a[1] if len(a) > 1 else default_fill
            # safe_int: size may be na / float NaN (int(nan) raises)
            return f"([{fill}] * max(0, safe_int({size})) if safe_int({size}) > 0 else [])"
        if func_name == "array_sort":
            # Mutates in place; return id (Pine void / chain-friendly).
            # Forms: (id), (id, order), (id, order, sort_field), sort_field= kw.
            a = ra(args, kwargs, ("id", "order", "sort_field"))
            if not a:
                return "[]"
            arr = a[0]
            order = a[1] if len(a) > 1 else None
            sort_field = a[2] if len(a) > 2 else kwargs.get("sort_field")
            # Prefer helper (na-last + UDT/dict field key) over inline lambda
            if sort_field is not None and order is not None:
                return f"array_sort({arr}, {order}, {sort_field})"
            if sort_field is not None:
                return f"array_sort({arr}, 'ascending', {sort_field})"
            if order is not None:
                return f"array_sort({arr}, {order})"
            return f"array_sort({arr})"
        if func_name == "array_reverse":
            a = ra(args, kwargs, ("id",))
            return f"({a[0]}.reverse(), {a[0]})[1]" if a else "[]"
        if func_name == "array_from":
            return f"[{', '.join(args)}]" if args else "[]"
        if func_name == "array_copy":
            a = ra(args, kwargs, ("id",))
            if not a:
                return "[]"
            # Route through a builtin rather than inlining `list(x) if
            # isinstance(x, ...)`. The inline form emits `list(None)` for
            # array.copy(na): dead code behind the guard, but misleading text
            # that a reader (and tests/test_set06_udt_switch_drawing.py) treat
            # as a crash.
            return f"array_copy_value({a[0]})"
        if func_name == "array_concat":
            # array.concat(id1, id2) — append id2 onto id1 (mutate) and return id1
            a = ra(
                args,
                kwargs,
                ("id1", "id2"),
                aliases={"id": "id1", "other": "id2"},
            )
            if len(a) >= 2:
                return (
                    f"((lambda __a, __b: (__a.extend(list(__b or [])), __a)[1])"
                    f"({a[0]} if {a[0]} is not None else [], {a[1]}))"
                )
            return f"list({a[0]} or [])" if a else "[]"
        if func_name == "array_covariance":
            a = ra(args, kwargs, ("id1", "id2", "biased"))
            if len(a) >= 3:
                return f"array_covariance({a[0]}, {a[1]}, {a[2]})"
            if len(a) >= 2:
                return f"array_covariance({a[0]}, {a[1]})"
            return "np.nan"
        if func_name == "matrix_copy":
            a = ra(args, kwargs, ("id",))
            return f"[list(__row) for __row in {a[0]}]" if a else "[]"
        if func_name == "array_slice":
            a = ra(args, kwargs, ("id", "index_from", "index_to"))
            if len(a) >= 3:
                return f"({a[0]}[int({a[1]}):int({a[2]})])"
            if len(a) == 2:
                return f"({a[0]}[int({a[1]}):])"
            return f"list({a[0]})" if a else "[]"
        if func_name == "array_push":
            a = ra(args, kwargs, ("id", "value"))
            # safe_list_append: no-op when id is float/None (misclassified series)
            if len(a) > 1:
                return f"safe_list_append({a[0]}, {a[1]})"
            if a:
                return f"safe_list_append({a[0]}, np.nan)"
            return ""
        if func_name == "array_pop":
            a = ra(args, kwargs, ("id",))
            return f"safe_list_pop({a[0]})" if a else "np.nan"
        if func_name == "array_shift":
            a = ra(args, kwargs, ("id",))
            return f"safe_list_pop({a[0]}, 0)" if a else "np.nan"
        if func_name == "array_unshift":
            a = ra(args, kwargs, ("id", "value"))
            if len(a) > 1:
                return f"safe_list_insert({a[0]}, 0, {a[1]})"
            if a:
                return f"safe_list_insert({a[0]}, 0, np.nan)"
            return ""
        if func_name == "array_get":
            a = ra(args, kwargs, ("id", "index", "column"), aliases={"col": "column", "row": "index"})
            # matrix.get(row, column) when 3 args (never ``len()`` a numpy scalar)
            if len(a) >= 3:
                return f"matrix_get({a[0]}, {a[1]}, {a[2]})"
            if len(a) >= 2:
                # udt_index: works for list/ndarray and UDT dicts (complex as
                # {'real':…,'imag':…} passed where float[] is expected).
                return f"udt_index({a[0]}, {a[1]})"
            return "np.nan"
        if func_name == "array_set":
            # Method ``m.set(row, col, val)`` → 4 args after id prepend.
            # Method ``a.set(index, val)`` → 3 args.
            # array_set_at grows a positive OOB index, counts a negative Pine
            # index from the end, and treats na as a no-op. Keep one helper so
            # the generated IR and the interpret path cannot drift.
            a = ra(
                args,
                kwargs,
                ("id", "index", "value", "column"),
                aliases={"col": "column", "row": "index"},
            )
            if len(args) >= 4:
                # Expression-safe mutate-and-return (method ``m.set(r, c, v)``).
                return (
                    f"((lambda __m: (__m[int({args[1]})].__setitem__(int({args[2]}), {args[3]}), __m)[1])({args[0]}))"
                )
            if len(args) >= 3:
                return f"array_set_at({args[0]}, {args[1]}, {args[2]})"
            if len(a) >= 3:
                return f"array_set_at({a[0]}, {a[1]}, {a[2]})"
            return ""
        if func_name == "array_size":
            a = ra(args, kwargs, ("id",))
            # na id → na. safe_len(None) is 0; do not use it for array.size(na).
            return f"array_size_value({a[0]})" if a else "0"
        if func_name == "array_range":
            # Pine array.range(id) = max - min; not Python range()
            a = ra(args, kwargs, ("id",))
            if a:
                return f"array_range({a[0]})"
            if args:
                return f"array_range({args[0]})"
            return "np.nan"
        if func_name == "array_clear":
            a = ra(args, kwargs, ("id",))
            return f"safe_list_clear({a[0]})" if a else ""
        if func_name == "array_remove":
            a = ra(args, kwargs, ("id", "index"))
            if len(a) > 1:
                return f"array_remove_at({a[0]}, {a[1]})"
            if a:
                return f"safe_list_pop({a[0]})"
            return "np.nan"
        if func_name == "array_includes":
            a = ra(args, kwargs, ("id", "value"))
            if len(a) > 1:
                return f"safe_contains({a[0]}, {a[1]})"
            return "False"
        if func_name == "array_join":
            a = ra(args, kwargs, ("id", "separator"))
            if len(a) > 1:
                return f"(str({a[1]}).join(str(x) for x in {a[0]}))"
            if a:
                return f"(''.join(str(x) for x in {a[0]}))"
            return "''"
        if func_name in ("matrix_new", "matrix_new_float", "matrix_new_int"):
            a = ra(
                args,
                kwargs,
                ("rows", "columns", "initial_value"),
                aliases={
                    "cols": "columns",
                    "initial": "initial_value",
                    "value": "initial_value",
                },
            )
            rows = a[0] if a else "0"
            cols = a[1] if len(a) > 1 else "0"
            fill = a[2] if len(a) > 2 else "np.nan"
            return f"[[{fill} for _c in range(int({cols}))] for _r in range(int({rows}))]"
        if func_name == "matrix_get":
            a = ra(args, kwargs, ("id", "row", "column"), aliases={"col": "column"})
            if len(a) >= 3:
                return f"matrix_get({a[0]}, {a[1]}, {a[2]})"
            return "np.nan"
        if func_name == "matrix_set":
            a = ra(
                args,
                kwargs,
                ("id", "row", "column", "value"),
                aliases={"col": "column"},
            )
            if len(a) >= 4:
                # Expression-safe: ``x = matrix.set(...)`` / ternary / implicit
                # UDF return cannot embed a ``m[r][c] = v`` statement.
                return f"((lambda __m: (__m[int({a[1]})].__setitem__(int({a[2]}), {a[3]}), __m)[1])({a[0]}))"
            return ""
        if func_name == "matrix_rows":
            a = ra(args, kwargs, ("id",))
            return f"matrix_rows({a[0]})" if a else "0"
        if func_name == "matrix_columns":
            a = ra(args, kwargs, ("id",))
            return f"matrix_columns({a[0]})" if a else "0"
        if func_name == "matrix_fill":
            a = ra(args, kwargs, ("id", "value"))
            if len(a) >= 2:
                return f"[__r.__setitem__(__c, {a[1]}) for __r in {a[0]} for __c in range(len(__r))]"
            return ""
        if func_name in ("matrix_avg", "matrix_sum", "matrix_max", "matrix_min"):
            a = ra(args, kwargs, ("id",))
            if not a:
                return "np.nan" if func_name != "matrix_sum" else "0.0"
            if func_name == "matrix_sum":
                return f"safe_sum({a[0]})"
            if func_name == "matrix_avg":
                return f"((safe_sum({a[0]})) / (max(1, sum(len(__r) for __r in ({a[0]} or [])))) if {a[0]} else np.nan)"
            if func_name == "matrix_max":
                return f"safe_max({a[0]})"
            return f"safe_min({a[0]})"
        if func_name == "matrix_row":
            a = ra(args, kwargs, ("id", "row"))
            if len(a) >= 2:
                return f"(list({a[0]}[int({a[1]})]) if {a[0]} and 0 <= int({a[1]}) < len({a[0]}) else [])"
            return "[]"
        if func_name == "matrix_col":
            a = ra(args, kwargs, ("id", "column"), aliases={"col": "column"})
            if len(a) >= 2:
                return (
                    f"([__r[int({a[1]})] for __r in {a[0]} if __r and 0 <= int({a[1]}) < len(__r)] if {a[0]} else [])"
                )
            return "[]"
        if func_name == "matrix_submatrix":
            a = ra(
                args,
                kwargs,
                ("id", "from_row", "to_row", "from_column", "to_column"),
                aliases={
                    "from_col": "from_column",
                    "to_col": "to_column",
                },
            )
            if not a:
                return "[]"
            m = a[0]
            fr = a[1] if len(a) > 1 else "0"
            tr = a[2] if len(a) > 2 else f"len({m})"
            fc = a[3] if len(a) > 3 else "0"
            tc = a[4] if len(a) > 4 else None
            if tc is None:
                return f"([__r[int({fc}):] for __r in ({m} or [])[int({fr}):int({tr})]])"
            return f"([__r[int({fc}):int({tc})] for __r in ({m} or [])[int({fr}):int({tr})]])"
        if func_name in ("matrix_add_col", "matrix_add_column"):
            a = ra(
                args,
                kwargs,
                ("id", "column", "array_id"),
                aliases={
                    "col": "column",
                    "array": "array_id",
                    "id_array": "array_id",
                    "index": "column",
                },
            )
            # Prefer helper (handles empty matrix: column data defines row count)
            if not a:
                return "[]"
            if len(a) >= 3:
                return f"matrix_add_col({a[0]}, {a[1]}, {a[2]})"
            if len(a) == 2:
                return f"matrix_add_col({a[0]}, {a[1]})"
            return f"matrix_add_col({a[0]})"
        if func_name in ("matrix_remove_col", "matrix_remove_column"):
            a = ra(args, kwargs, ("id", "column"), aliases={"col": "column", "index": "column"})
            if len(a) >= 2:
                return f"matrix_remove_col({a[0]}, {a[1]})"
            if a:
                return f"matrix_remove_col({a[0]}, 0)"
            return "[]"
        if func_name == "matrix_remove_row":
            a = ra(args, kwargs, ("id", "row"), aliases={"index": "row"})
            if len(a) >= 2:
                return f"matrix_remove_row({a[0]}, {a[1]})"
            if a:
                return f"matrix_remove_row({a[0]}, 0)"
            return "[]"
        if func_name == "matrix_add_row":
            a = ra(
                args,
                kwargs,
                ("id", "row", "array_id"),
                aliases={"array": "array_id", "row_id": "array_id", "index": "row"},
            )
            if not a:
                return "[]"
            if len(a) >= 3:
                return f"matrix_add_row({a[0]}, {a[1]}, {a[2]})"
            if len(a) == 2:
                return f"matrix_add_row({a[0]}, {a[1]})"
            return f"matrix_add_row({a[0]})"
        if func_name == "matrix_reshape":
            a = ra(args, kwargs, ("id", "rows", "columns"), aliases={"cols": "columns"})
            if len(a) >= 3:
                return f"matrix_reshape({a[0]}, {a[1]}, {a[2]})"
            if a:
                return f"matrix_reshape({a[0]}, 0, 0)"
            return "[]"
        if func_name == "matrix_swap_rows":
            a = ra(args, kwargs, ("id", "row1", "row2"), aliases={"row_1": "row1", "row_2": "row2"})
            if len(a) >= 3:
                return f"matrix_swap_rows({a[0]}, {a[1]}, {a[2]})"
            return a[0] if a else "[]"
        if func_name == "matrix_swap_columns":
            a = ra(
                args,
                kwargs,
                ("id", "column1", "column2"),
                aliases={"col1": "column1", "col2": "column2"},
            )
            if len(a) >= 3:
                return f"matrix_swap_columns({a[0]}, {a[1]}, {a[2]})"
            return a[0] if a else "[]"
        if func_name == "matrix_sort":
            # matrix.sort(id, order?) — sort each row in place (object-mode stub)
            a = ra(args, kwargs, ("id", "order"))
            if not a:
                return "[]"
            return f"((lambda __m: [__r.sort() for __r in (__m or []) if isinstance(__r, list)] or __m)({a[0]}))"
        if func_name == "matrix_reverse":
            a = ra(args, kwargs, ("id",))
            if not a:
                return "[]"
            return f"((lambda __m: [__r.reverse() for __r in (__m or []) if isinstance(__r, list)] or __m)({a[0]}))"
        if func_name == "matrix_eigenvalues":
            a = ra(args, kwargs, ("id",))
            # Stub: empty list (full eigen not required for corpus compile)
            return "[]"
        if func_name == "matrix_eigenvectors":
            a = ra(args, kwargs, ("id",))
            return "[]"
        if func_name == "matrix_rank":
            a = ra(args, kwargs, ("id",))
            return f"(len({a[0]}) if {a[0]} else 0)" if a else "0"
        if func_name == "matrix_trace":
            a = ra(args, kwargs, ("id",))
            if not a:
                return "0.0"
            return (
                f"(sum(safe_float({a[0]}[__i][__i]) for __i in range(min(len({a[0]} or []), "
                f"len(({a[0]} or [[]])[0]) if {a[0]} else 0))) if {a[0]} else 0.0)"
            )
        if func_name == "array_sort_indices":
            a = ra(args, kwargs, ("id", "order", "sort_field"))
            if not a:
                return "[]"
            sort_field = a[2] if len(a) > 2 else kwargs.get("sort_field")
            if sort_field is not None and len(a) > 1:
                return f"array_sort_indices({a[0]}, {a[1]}, {sort_field})"
            if sort_field is not None:
                return f"array_sort_indices({a[0]}, 'ascending', {sort_field})"
            if len(a) > 1:
                return f"array_sort_indices({a[0]}, {a[1]})"
            return f"array_sort_indices({a[0]})"
        if func_name == "array_fill":
            a = ra(args, kwargs, ("id", "value", "index_from", "index_to"))
            if not a:
                return ""
            val = a[1] if len(a) > 1 else "np.nan"
            if len(a) >= 4:
                return f"array_fill({a[0]}, {val}, {a[2]}, {a[3]})"
            if len(a) == 3:
                return f"array_fill({a[0]}, {val}, {a[2]})"
            # Dual: matrix (list-of-lists) fills each cell; flat array fills slots
            return f"array_fill({a[0]}, {val})"
        if func_name == "array_mode":
            a = ra(args, kwargs, ("id",))
            return f"array_mode({a[0]})" if a else "np.nan"
        if func_name == "array_standardize":
            a = ra(args, kwargs, ("id",))
            return f"array_standardize({a[0]})" if a else "[]"
        if func_name == "array_normalized":
            a = ra(args, kwargs, ("id",))
            return f"array_normalized({a[0]})" if a else "[]"
        if func_name == "array_stdev":
            a = ra(args, kwargs, ("id",))
            if a:
                return f"(float(np.std({a[0]})) if {a[0]} and len({a[0]}) > 0 else np.nan)"
            return "np.nan"
        if func_name == "array_variance":
            a = ra(args, kwargs, ("id",))
            if a:
                return f"(float(np.var({a[0]})) if {a[0]} and len({a[0]}) > 0 else np.nan)"
            return "np.nan"
        if func_name == "array_avg":
            a = ra(args, kwargs, ("id",))
            # safe_sum skips non-numeric (str/color/line handles) so multi-script
            # corpus files that reuse name ``a`` across examples do not TypeError.
            return (
                f"((safe_sum({a[0]})) / (safe_len({a[0]}) if safe_len({a[0]}) else 1) if safe_len({a[0]}) else np.nan)"
                if a
                else "np.nan"
            )
        if func_name == "array_min":
            a = ra(args, kwargs, ("id",))
            return f"safe_min({a[0]})" if a else "np.nan"
        if func_name == "array_max":
            a = ra(args, kwargs, ("id",))
            return f"safe_max({a[0]})" if a else "np.nan"
        if func_name == "array_sum":
            a = ra(args, kwargs, ("id",))
            return f"safe_sum({a[0]})" if a else "0.0"
        if func_name == "array_first":
            a = ra(args, kwargs, ("id",))
            return f"({a[0]}[0] if {a[0]} else np.nan)" if a else "np.nan"
        if func_name == "array_last":
            a = ra(args, kwargs, ("id",))
            return f"({a[0]}[-1] if {a[0]} else np.nan)" if a else "np.nan"
        if func_name in (
            "array_binary_search",
            "array_binary_search_leftmost",
            "array_binary_search_rightmost",
        ):
            # Forms: (id, value), (id, value, sort_field), sort_field= kw.
            a = ra(args, kwargs, ("id", "value", "sort_field"))
            if len(a) >= 3:
                return f"{func_name}({a[0]}, {a[1]}, {a[2]})"
            if len(a) >= 2:
                return f"{func_name}({a[0]}, {a[1]})"
            return "-1"
        if func_name == "array_indexof":
            a = ra(args, kwargs, ("id", "value"))
            if len(a) >= 2:
                return f"({a[0]}.index({a[1]}) if {a[0]} is not None and {a[1]} in {a[0]} else -1)"
            return "-1"
        if func_name == "array_lastindexof":
            a = ra(args, kwargs, ("id", "value"))
            if len(a) >= 2:
                return (
                    f"((len({a[0]}) - 1 - {a[0]}[::-1].index({a[1]})) "
                    f"if {a[0]} is not None and {a[1]} in {a[0]} else -1)"
                )
            return "-1"
        if func_name == "array_insert":
            a = ra(args, kwargs, ("id", "index", "value"))
            if len(a) >= 3:
                return f"safe_list_insert({a[0]}, {a[1]}, {a[2]})"
            return ""
        if func_name == "array_median":
            a = ra(args, kwargs, ("id",))
            if a:
                return f"(float(np.median({a[0]})) if {a[0]} and len({a[0]}) > 0 else np.nan)"
            return "np.nan"
        # Unknown array_*/matrix_* — no-op-ish stub rather than crash
        if args:
            return f"{func_name}({', '.join(args)})"
        if kwargs:
            parts = [f"{k}={v}" for k, v in kwargs.items()]
            return f"{func_name}({', '.join(parts)})"
        return "np.nan"

    def _emit_strategy_attr(self, attr: str) -> str:
        """Map strategy.long/position_size/… for compile path."""
        if attr in ("long", "short"):
            return repr(attr)
        # Nested constants strategy.oca.reduce etc. come as strategy_oca via Call
        series_map = {
            "position_size": "__strategy.position_size",
            "position_avg_price": "__strategy.position_avg_price",
            "position_entry_name": "__strategy.position_entry_name",
            "netprofit": "__strategy.netprofit",
            "equity": "__strategy.equity",
            "closedtrades": "__strategy.closed_trades",
            # open_entry_count tracks open_legs (pyramiding-aware); 0 when flat.
            "opentrades": "__strategy.open_entry_count",
            "initial_capital": "__strategy.initial_capital",
            "leverage": "__strategy.leverage",
            "max_drawdown": "__strategy.max_drawdown",
            "max_runup": "__strategy.max_runup",
            "max_drawdown_percent": "__strategy.max_drawdown_percent",
            "max_runup_percent": "__strategy.max_runup_percent",
            "openprofit": "__strategy.openprofit",
            "openprofit_percent": "__strategy.openprofit_percent",
            "grossprofit": "__strategy.grossprofit",
            "grossprofit_percent": "__strategy.grossprofit_percent",
            "grossloss": "__strategy.grossloss",
            "grossloss_percent": "__strategy.grossloss_percent",
            "netprofit_percent": "__strategy.netprofit_percent",
            "wintrades": "__strategy.wintrades",
            "losstrades": "__strategy.losstrades",
            "eventrades": "__strategy.eventrades",
            "max_contracts_held_all": "__strategy.max_contracts_held_all",
            "max_contracts_held_long": "__strategy.max_contracts_held_long",
            "max_contracts_held_short": "__strategy.max_contracts_held_short",
            "margin_liquidation_price": "__strategy.margin_liquidation_price",
            "cash": "__strategy.cash",
            "avg_trade": "__strategy.avg_trade",
            "avg_winning_trade": "__strategy.avg_winning_trade",
            "avg_losing_trade": "__strategy.avg_losing_trade",
            "account_currency": "__strategy.account_currency",
            "closedtrades_first_index": "__strategy.closedtrades_first_index",
        }
        if attr in series_map:
            self.object_mode = True
            self.uses_strategy = True
            # Always allocate end-of-bar history buffers (used by [n] subscripts).
            self.arrays.add("__strategy_position_size_arr")
            self.arrays.add("__strategy_position_avg_price_arr")
            self.arrays.add("__strategy_closed_trades_arr")
            return series_map[attr]
        # Qty type / risk / avg-price constants used as values (not broker properties)
        if attr in (
            "percent_of_equity",
            "fixed",
            "cash",
            "cash_per_order",
            "cash_per_contract",
            "long",
            "short",
            "all",
            "avg_price_stock",
            "avg_price_futures",
            "avg_price_inverse",
        ):
            self.object_mode = True
            self.uses_strategy = True
            # Strip avg_price_ prefix so strategy.avg_price_futures → "futures"
            if attr.startswith("avg_price_"):
                return repr(attr[len("avg_price_") :])
            return repr(attr)
        # oca / commission nested attrs: strategy.oca → leave for outer attr
        if attr in ("oca", "commission", "direction", "risk", "avg_price"):
            return f"strategy_{attr}"
        self.object_mode = True
        self.uses_strategy = True
        return f"__strategy.{attr}"

    _TIMEFRAME_ATTRS = frozenset(
        {
            "period",
            "main_period",
            "multiplier",
            "isintraday",
            "isdaily",
            "isweekly",
            "ismonthly",
            "isseconds",
            "isinseconds",
            "isminutes",
            "ishours",
            "isdwm",
        }
    )

    def _timeframe_compile_expr(self, attr: str) -> str | None:
        """Lower ``timeframe.*`` / flattened ``timeframe_*`` to a run-time chart lookup.

        The host installs the chart period (``set_chart_timeframe``) before the
        run, so generated code is timeframe-agnostic and stays cacheable by
        source. Unknown attributes return ``None``.
        """
        if attr == "in_seconds":
            self.object_mode = True
            return "chart_timeframe_in_seconds()"
        if attr in self._TIMEFRAME_ATTRS:
            self.object_mode = True
            return f"chart_timeframe({attr!r})"
        return None

    def _syminfo_compile_expr(self, attr: str) -> str | None:
        """Lower ``syminfo.*`` / flattened ``syminfo_*`` to a compile expression.

        Chart identity uses :func:`chart_ticker` helpers so Runtime can inject
        the live symbol. Unknown numeric/fundamental fields are ``None`` here
        so the caller emits ``np.nan`` (not ``0.0``).
        """
        if attr == "ticker":
            self.object_mode = True
            return "chart_ticker()"
        if attr in ("tickerid", "root"):
            self.object_mode = True
            return "chart_tickerid()" if attr == "tickerid" else "chart_ticker()"
        if attr == "prefix":
            self.object_mode = True
            return "chart_prefix()"
        stubs = {
            "mintick": "0.01",
            "pointvalue": "1.0",
            "currency": repr("USD"),
            "basecurrency": repr("USD"),
            "type": repr("stock"),
            "description": "chart_tickerid()",
            "timezone": "chart_timezone()",
            "session": repr("0930-1600"),
            "period": repr("1D"),
            "mincontract": "1.0",
            "volumetype": repr("base"),
        }
        if attr in stubs:
            val = stubs[attr]
            if val.startswith("'") or val.startswith('"') or val.startswith("chart_"):
                self.object_mode = True
            return val
        return None

    def _color_const(self, name: str) -> str:
        colors = {
            "red": "#F23645",
            "green": "#22AB94",
            "blue": "#2962FF",
            "white": "#FFFFFF",
            "black": "#000000",
            "gray": "#787B86",
            "grey": "#787B86",
            "yellow": "#FDD835",
            "orange": "#FF6D00",
            "purple": "#7B1FA2",
            "teal": "#089981",
            "aqua": "#00BCD4",
            "lime": "#00E676",
            "maroon": "#880E4F",
            "navy": "#311B92",
            "olive": "#808000",
            "silver": "#B2B5BE",
            "fuchsia": "#E040FB",
        }
        return colors.get(name, "#000000")

    def visit_Specialize(self, node: ast.Specialize):
        # map.new<string,float> → treat as map.new
        return self.visit(node.value)

    def visit_Call(self, node: ast.Call):
        """Lower Pine calls: ta/math/array/matrix/map/strategy/drawing/UDFs.

        Large dispatch: namespace attrs, method-style TA, bare collection verbs,
        strategy/drawing (force object mode), and :meth:`_emit_user_func_call`.
        Unknown ``alias.method(...)`` library stubs emit ``np.nan`` (Pine na).
        """
        # Resolve function name (unwrap Specialize for map.new<K,V>())
        func = node.func
        if isinstance(func, ast.Specialize):
            func = func.value

        method_src: str | None = None  # set for method-style TA (expr.rma(p))
        import_lib_method = False  # unknown ``import … as alias`` method call
        lib_alias = func.value.id if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) else None
        if isinstance(func, ast.Name):
            func_name = func.id
        elif isinstance(func, ast.Attribute):
            if (
                isinstance(func.value, ast.Attribute)
                and isinstance(func.value.value, ast.Name)
                and func.value.value.id == "strategy"
                and func.value.attr in ("opentrades", "closedtrades")
            ):
                # Must not visit opentrades first (count expr) or we get
                # "0 if … else 1_entry_price(0)" which is invalid Python.
                func_name = f"strategy_{func.value.attr}_{func.attr}"
            elif (
                isinstance(func.value, ast.Attribute)
                and isinstance(func.value.value, ast.Name)
                and func.value.value.id == "strategy"
                and func.value.attr == "risk"
            ):
                # strategy.risk.* → strategy_risk_* (emit subset on CompileStrategyBroker)
                func_name = f"strategy_risk_{func.attr}"
            elif isinstance(func.value, ast.Name) and func.value.id == "log":
                func_name = f"log_{func.attr}"
            elif isinstance(func.value, ast.Name) and func.value.id == "ticker":
                # ticker.heikinashi / ticker.new / ticker.modify → symbol stub
                func_name = f"ticker_{func.attr}"
            elif isinstance(func.value, ast.Name) and func.value.id in self.import_aliases:
                # Library methods: ae.index_2d_to_1d / agen.sequence_float / …
                # Do not pass the alias as method_src (undefined free var).
                # BUT: ``import reference Pine/ta/7`` (alias ``ta``) / math / str / …
                # must keep namespace prefix so ``ta.rma`` → ``ta_rma``, not bare
                # ``rma`` (which collides with user ``method rma`` → recursion).
                alias = func.value.id
                if alias in _NS or alias in (
                    "ta",
                    "math",
                    "str",
                    "array",
                    "matrix",
                    "map",
                    "color",
                    "strategy",
                    "input",
                    "request",
                    "ticker",
                    "timeframe",
                    "runtime",
                    "log",
                    "barstate",
                    "session",
                    "syminfo",
                    "timenow",
                ):
                    func_name = f"{alias}_{func.attr}"
                else:
                    func_name = func.attr
                    # Fall through so named helpers (sequence_float, unshift, …)
                    # still match; the unknown-call stub emits np.nan.
                    import_lib_method = True
            elif isinstance(func.value, ast.Name) and func.value.id in self.udt_types and func.attr == "new":
                return self._emit_udt_new(func.value.id, node)
            elif isinstance(func.value, ast.Name) and func.value.id in self.udt_types and func.attr == "copy":
                # Type.copy(instance) → shallow dict copy (not array_copy → list(Type))
                self.object_mode = True
                inst = "None"
                for arg in node.args:
                    if hasattr(arg, "value"):
                        if getattr(arg, "name", None) in (None, "id", "this", "source"):
                            inst = self.visit(arg.value)
                            break
                        if getattr(arg, "name", None):
                            continue
                    else:
                        inst = self.visit(arg)
                        break
                else:
                    if node.args:
                        raw0 = node.args[0]
                        inst = self.visit(raw0.value if hasattr(raw0, "value") else raw0)
                return f"(dict({inst}) if isinstance({inst}, dict) else (dict({inst}) if {inst} is not None else {{}}))"
            elif isinstance(func.value, ast.Name) and func.value.id in self.udt_vars and func.attr == "copy":
                # instance.copy() method form on UDT series/scalar
                self.object_mode = True
                method_src = self.visit(func.value)
                return f"(dict({method_src}) if isinstance({method_src}, dict) else {{}})"
            elif (
                func.attr == "new"
                and isinstance(func.value, ast.Attribute)
                and isinstance(func.value.value, ast.Name)
                and (
                    (func.value.value.id, func.value.attr) in self.library_types
                    or (func.value.value.id, func.value.attr) in self.library_types_skipped
                )
            ):
                # ``alias.Type.new(...)`` — exported library UDT constructor.
                lib_type_alias = func.value.value.id
                lib_type_name = func.value.attr
                registered = self.library_types.get((lib_type_alias, lib_type_name))
                if registered:
                    return self._emit_udt_new(registered, node)
                skipped_reason = self.library_types_skipped.get((lib_type_alias, lib_type_name))
                if skipped_reason:
                    self.library_inline_error = f"library type {lib_type_alias}.{lib_type_name} is not supported: {skipped_reason}; use mode=interpret or auto"
                    return "np.nan"
            elif (
                isinstance(func.value, ast.Name)
                and func.value.id == "array"
                and func.attr == "size"
                and self._array_size_arg_is_stub(node)
            ):
                # Namespace form ``array.size(stub)`` must match the method form
                # ``stub.size()`` (0) on both hosts. The stub arg lowers to na,
                # so the generic ``array_size_value(na)`` path would diverge
                # from interpret, whose ``_StubLib`` is an empty collection.
                return "0"
            elif isinstance(func.value, ast.Name) and func.value.id in _NS:
                func_name = f"{func.value.id}_{func.attr}"
            elif func.attr in ("size", "length", "len") and self._is_library_stub_receiver(func.value):
                # Interpret's import stub returns 0 for ``size``/``length``/``len``
                # on any member chain. Mirror it so ``zigZag.pivots.size() < 2``
                # triggers the script's own runtime.error instead of na < 2.
                self.object_mode = True
                return "0"
            elif func.attr in _METHOD_TA:
                # Method-style TA: ``(expr).rma(p)`` → ta.rma(expr, p)
                method_src = self.visit(func.value)
                if func.attr in ("fixnan", "nz"):
                    func_name = func.attr
                else:
                    func_name = f"ta_{func.attr}"
            elif func.attr in _ARRAY_METHODS and self._call_prefers_array_method(func):
                # ``labels.push(x)`` is array.push. A user ``method push(label, …)``
                # must not steal the field call or the wrapper recurses.
                method_src = self.visit(func.value)
                func_name = _ARRAY_METHODS[func.attr]
                self.object_mode = True
            elif (
                self.in_function
                and getattr(self, "_current_func_name", None) == func.attr
                and (drawing_ns := self._drawing_builtin_ns(func)) is not None
                and (func.attr.startswith(("set_", "get_")) or func.attr == "delete")
            ):
                # ``method set_xy(label id, ...) => id.set_xy(...)`` must call
                # the host builtin. Routing it back to the user method recurses
                # on the first bar (RecursionError). Call sites outside the
                # method still use the user wrapper so chaining keeps the handle.
                method_src = self.visit(func.value)
                func_name = f"{drawing_ns}_{func.attr}"
                self.object_mode = True
            elif func.attr in self.user_funcs and self._udf_formal_count(func.attr) >= 1:
                # User method: ``x.mg(6)`` / ``Close.linreg(8).mg(6)`` → mg(src, 6)
                # Only when the UDF has ≥1 formal so the receiver can bind as
                # the first arg. Zero-arg free funcs (e.g. ``update()``) must
                # not steal ``obj.update()`` library/UDT methods.
                method_src = self.visit(func.value)
                func_name = func.attr
            elif func.attr in ("max", "min"):
                # Float/series .max/.min must not steal array.max/array.min.
                #  - no extra args → ta.max/min (running extreme of series)
                #  - extra arg looks like length/const → ta.max(src, len)
                #  - extra arg is another series/value → math.max(a, b)
                #  - receiver is array/list handle → array.max/min
                method_src = self.visit(func.value)
                recv_name = func.value.id if isinstance(func.value, ast.Name) else None
                recv_is_array_name = recv_name is not None and (
                    recv_name in self.scalar_vars or recv_name in self.map_vars
                )
                looks_series = (
                    method_src.endswith("[__bar_idx]")
                    or self._is_series_arr_expr(method_src)
                    or method_src.startswith("numba_")
                    or method_src.startswith("np.")
                )
                if recv_is_array_name or not looks_series:
                    func_name = _ARRAY_METHODS[func.attr]
                    self.object_mode = True
                elif not node.args:
                    func_name = f"ta_{func.attr}"
                else:
                    first = node.args[0]
                    raw = first.value if hasattr(first, "value") else first
                    is_len = isinstance(raw, ast.Constant) and isinstance(getattr(raw, "value", None), (int, float))
                    func_name = f"ta_{func.attr}" if is_len else f"math_{func.attr}"
            elif func.attr in _MAP_METHODS and self._call_is_map_method(func, node):
                # ``.get`` is also in _ARRAY_METHODS; map receivers / string keys
                # must not lower as array_get / matrix.get (int("close")).
                method_src = self.visit(func.value)
                func_name = _MAP_METHODS[func.attr]
                self.object_mode = True
            elif (
                isinstance(func.value, ast.Attribute)
                and func.value.attr == "point"
                and isinstance(func.value.value, ast.Name)
                and func.value.value.id == "chart"
            ):
                # Must run before ``copy`` → array_copy (``chart.point.copy(pt)``).
                func_name = f"chart_point_{func.attr}"
                self.object_mode = True
            elif (
                func.attr == "copy"
                and isinstance(func.value, ast.Name)
                and func.value.id in ("box", "label", "line", "linefill", "polyline", "table")
            ):
                # ``box.copy(id)`` is a drawing clone, not array.copy.
                self.object_mode = True
                src = "None"
                for arg in node.args:
                    src = self.visit(arg.value) if hasattr(arg, "value") else self.visit(arg)
                    break
                return f"(dict({src}) if isinstance({src}, dict) else {{'kind': {func.value.id!r}}})"
            elif func.attr in _ARRAY_METHODS:
                method_src = self.visit(func.value)
                func_name = _ARRAY_METHODS[func.attr]
                self.object_mode = True
            elif func.attr in _MAP_METHODS:
                method_src = self.visit(func.value)
                func_name = _MAP_METHODS[func.attr]
                self.object_mode = True
            elif func.attr in _TABLE_METHODS:
                method_src = self.visit(func.value)
                func_name = _TABLE_METHODS[func.attr]
                self.object_mode = True
            else:
                # Unknown method on a value — still call as func(src, …) not ``src_meth``
                if func.attr in self.library_skipped_methods and func.attr not in self.user_funcs:
                    self.library_inline_error = (
                        f"library method {func.attr} is not supported: "
                        f"{self.library_skipped_methods[func.attr]}; use mode=interpret or auto"
                    )
                    return "np.nan"
                method_src = self.visit(func.value)
                func_name = func.attr
                self.object_mode = True
        else:
            func_name = "unknown_func"

        args: list[str] = []
        kwargs: dict[str, str] = {}
        arg_nodes: list = []
        prev_fold_literal_color = self._fold_literal_color
        # Literal color metadata is foldable in numeric plot/fill/hline
        # argument positions and in bgcolor/plotshape, whose constant-color
        # forms are synthesized as numeric series. Object-only call sites
        # (drawings) keep the legacy pine_color_new helper and object mode.
        self._fold_literal_color = func_name in ("plot", "fill", "hline", "bgcolor", "plotshape")
        try:
            for arg in node.args:
                if hasattr(arg, "value"):
                    expr = self.visit(arg.value)
                    if getattr(arg, "name", None):
                        kwargs[str(arg.name)] = expr
                    else:
                        args.append(expr)
                        arg_nodes.append(arg.value)
                else:
                    args.append(self.visit(arg))
                    arg_nodes.append(arg)
        finally:
            self._fold_literal_color = prev_fold_literal_color
        if method_src is not None:
            args = [method_src, *args]
            recv_node = getattr(func, "value", None)
            arg_nodes = [recv_node, *arg_nodes]

        # Alias calls resolve before any builtin dispatch: a library export named
        # ``plot``/``alert``/``add`` must not be captured by the builtin handler.
        if import_lib_method and self.libraries:
            if self.library_inline_error:
                # Preserve the first, more specific import/body error.
                return "np.nan"
            mapped = self.library_methods.get((str(lib_alias), str(func_name)))
            if mapped and arg_nodes:
                # Receiver guard: a library UDT method must not be called with a
                # scalar (``lib.bump(close)``) — that would silently read a field
                # off a float and return na.
                declared = self.func_receiver_types.get(mapped)
                inferred = self._infer_udf_arg_type(arg_nodes[0], args[0] if args else None)
                if declared and inferred and self._udf_type_match_score(declared, inferred) < 0:
                    self.library_inline_error = (
                        f"library method {lib_alias}.{func_name} expects a {declared} receiver, "
                        f"got {inferred}; use mode=interpret or auto"
                    )
                    return "np.nan"
            if mapped and not kwargs:
                # Preserve the pre-existing strict short-call contract: a
                # missing required library argument must reach Python as a
                # TypeError, not be padded with np.nan by the UDF emitter.
                # Fill only consecutive trailing defaults; stop at the first
                # required missing arg and emit the short call.
                params = self.func_param_names.get(mapped) or []
                defaults = self.func_param_defaults.get(mapped) or {}
                short_args = list(args)
                if params and len(short_args) < len(params):
                    for pname in params[len(short_args) :]:
                        if pname not in defaults:
                            return f"{mapped}({', '.join(short_args)})"
                        short_args.append(defaults[pname])
                # All required args supplied: full UDF emitter for defaults,
                # ta/series state, and chart-context plumbing.
                return self._emit_user_func_call(mapped, args, {}, arg_nodes=arg_nodes)
            if mapped:
                # Keyword args bind by parameter name inside the UDF emitter
                # (same as interpret). A positional call that omits a required
                # arg stays on the short-call path above.
                return self._emit_user_func_call(mapped, args, kwargs, arg_nodes=arg_nodes)
            self.library_inline_error = (
                f"unsupported library method {lib_alias}.{func_name}; use mode=interpret or auto"
            )
            return "np.nan"

        # Instance-form UDF/UDT method whose name matches a builtin
        # (``b.plot()``, ``t.alert()``): the method must win over builtin
        # lowering, which only sees ``func_name`` and would otherwise hijack it.
        # Require a formal the receiver can bind to: a zero-arg free UDF
        # (``update()``) must not capture ``obj.update()`` on a library/UDT
        # stub — that emitted a 1-arg call to the generated function and raised
        # ``TypeError`` instead of returning na. Fall through to the zero-formal
        # guard below, which emits ``None``.
        if method_src is not None and func_name in self.user_funcs and self._udf_formal_count(func_name) >= 1:
            return self._emit_user_func_call(func_name, args, kwargs, arg_nodes=arg_nodes)

        # Bare collection verbs: push(arr, x) / put(map, k, v) / cell(...)
        if method_src is None and func_name in _BARE_COLLECTION:
            func_name = _BARE_COLLECTION[func_name]
            self.object_mode = True
        # chart.point.from_index / from_time / new / now / copy
        _chart_point_ctor = func_name in (
            "from_index",
            "chart_point_from_index",
            "point_from_index",
            "from_time",
            "chart_point_from_time",
            "point_from_time",
            "chart_point_new",
            "point_new",
            "chart_point_now",
            "point_now",
            "chart_point_copy",
            "point_copy",
        )
        # Bare ``.new`` / ``.now`` / ``.copy`` only when receiver is chart.point
        if not _chart_point_ctor and func_name in ("new", "now", "copy"):
            recv = getattr(node.func, "value", None)
            if (
                isinstance(recv, ast.Attribute)
                and recv.attr == "point"
                and isinstance(recv.value, ast.Name)
                and recv.value.id == "chart"
            ):
                _chart_point_ctor = True
            elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Attribute):
                if (
                    func.value.attr == "point"
                    and isinstance(func.value.value, ast.Name)
                    and func.value.value.id == "chart"
                ):
                    _chart_point_ctor = True
        if _chart_point_ctor:
            self.object_mode = True
            # Pine chart.point fields: time/index/price (+ x/y aliases for line stubs)
            # method_src was prepended for method form — strip for namespace ctors
            ctor_args = args
            if method_src is not None and len(ctor_args) >= 1:
                # chart.point.X(...) is Attribute call; method_src is "chart.point"
                # expression junk — drop leading receiver when it is not a point copy src
                if func_name in ("copy", "chart_point_copy", "point_copy"):
                    pass  # keep point arg
                elif method_src is not None:
                    # Namespace form wrongly got method_src; drop if first arg looks like ns
                    # (we rebuild from node.args below via ctor_args already including method_src)
                    ctor_args = args[1:] if args else args
            # Re-resolve from raw node.args to avoid method_src pollution
            ctor_args = []
            for arg in node.args:
                if hasattr(arg, "value"):
                    ctor_args.append(self.visit(arg.value))
                else:
                    ctor_args.append(self.visit(arg))
            attr = func.attr if isinstance(func, ast.Attribute) else func_name
            if attr in ("from_time",) or func_name in (
                "from_time",
                "chart_point_from_time",
                "point_from_time",
            ):
                t = ctor_args[0] if len(ctor_args) >= 1 else "np.nan"
                p = ctor_args[1] if len(ctor_args) >= 2 else "np.nan"
                return f"{{'x': {t}, 'y': {p}, 'time': {t}, 'index': np.nan, 'price': {p}}}"
            if attr in ("now",) or func_name in (
                "now",
                "chart_point_now",
                "point_now",
            ):
                p = ctor_args[0] if ctor_args else "np.nan"
                return (
                    f"{{'x': __bar_idx, 'y': {p}, 'time': (float(__bar_idx) * 60000.0), "
                    f"'index': __bar_idx, 'price': {p}}}"
                )
            if attr in ("copy",) or func_name in (
                "copy",
                "chart_point_copy",
                "point_copy",
            ):
                src_p = ctor_args[0] if ctor_args else "None"
                return (
                    f"(dict({src_p}) if isinstance({src_p}, dict) else "
                    f"{{'x': np.nan, 'y': np.nan, 'index': np.nan, 'price': np.nan}})"
                )
            # from_index / new(time, price) — time-or-index + price
            if len(ctor_args) >= 2:
                a0, a1 = ctor_args[0], ctor_args[1]
                if attr in ("new",) or func_name in ("chart_point_new", "point_new"):
                    return f"{{'x': {a0}, 'y': {a1}, 'time': {a0}, 'index': np.nan, 'price': {a1}}}"
                return f"{{'x': {a0}, 'y': {a1}, 'index': {a0}, 'price': {a1}}}"
            if len(ctor_args) >= 1:
                return f"{{'x': {ctor_args[0]}, 'y': np.nan, 'index': {ctor_args[0]}, 'price': np.nan}}"
            return "{'x': __bar_idx, 'y': np.nan, 'index': __bar_idx, 'price': np.nan}"
        if func_name in ("modify", "ticker_modify"):
            self.object_mode = True
            return args[0] if args else repr("SYMBOL")
        # ticker.heikinashi — chart HA transform (not a foreign symbol)
        if func_name in ("ticker_heikinashi", "heikinashi"):
            self._ensure_heikinashi_arrays()
            return repr("__HEIKINASHI__")
        # ticker.new — TV (prefix, ticker[, session, adjustment]) joins PREFIX:TICKER
        if func_name == "ticker_new":
            self.object_mode = True
            if len(args) >= 2:
                return f"(str({args[0]}) + ':' + str({args[1]}))"
            if args:
                return f"str({args[0]})"
            sym_kw = kwargs.get("symbol") or kwargs.get("ticker")
            if sym_kw is not None:
                return f"str({sym_kw})"
            return repr("SYMBOL")
        # ticker.heikinashi / ticker.standard / ticker.renko / …
        if func_name.startswith("ticker_"):
            self.object_mode = True
            if args:
                return f"str({args[0]})"
            return repr("SYMBOL")
        if func_name in ("max_bars_back", "max_bars_back_all"):
            return ""
        if func_name == "alert":
            return self._emit_alert_call(func_name, args, kwargs)

        if func_name in ("indicator", "study"):
            return ""
        if func_name == "library":
            # Libraries: force object mode; unknown imports/exports no-op rather than crash
            self.object_mode = True
            return ""
        if func_name == "strategy":
            # Capture declaration kwargs for CompileStrategyBroker
            self.uses_strategy = True
            self.object_mode = True
            for k, v in kwargs.items():
                self.strategy_kwargs[k] = v
            # also positional title is fine to ignore
            return ""

        if func_name == "input" or func_name.startswith("input_"):
            # Prefer explicit defval; else first positional value
            # (v5: input.int(2, title=..., group=...) — title/group are kwargs only)
            defval = kwargs.get("defval")
            if defval is None and args:
                # Skip title-like string positionals only when no numeric/bool defval
                # is present: first positional is almost always the default value.
                defval = args[0]
            # input.source → series (default close)
            if func_name == "input_source" or (func_name == "input" and kwargs.get("type", "").endswith("source")):
                if defval is not None:
                    return defval
                return "close_arr[__bar_idx]"
            # Version-like / string defaults stay as string (object mode)
            if defval is not None and (
                self._looks_like_version_string(defval)
                or self._is_quoted_string_expr(defval)
                or func_name
                in (
                    "input_string",
                    "input_text_area",
                    "input_color",
                    "input_symbol",
                    "input_timeframe",
                    "input_session",
                )
            ):
                self.object_mode = True
                return defval if defval is not None else "''"
            if defval is not None:
                return defval
            # string/bool inputs without defval
            if func_name in ("input_string", "input_text_area"):
                self.object_mode = True
                return "''"
            if func_name == "input_bool":
                return "False"
            if func_name in (
                "input_color",
                "input_symbol",
                "input_timeframe",
                "input_session",
            ):
                self.object_mode = True
                return "''"
            return "0.0"

        # strategy.entry / close / order / cancel …
        if func_name.startswith("strategy_opentrades_") or func_name.startswith("strategy_closedtrades_"):
            return self._emit_strategy_trade_query(func_name[len("strategy_") :], args, kwargs)

        if func_name.startswith("strategy_"):
            return self._emit_strategy_call(func_name, args, kwargs)

        # Bare risk helpers sometimes appear after nested attr lowering
        if func_name in (
            "max_cons_loss_days",
            "max_cons_loss_days_percent",
            "max_drawdown",
            "max_intraday_loss",
            "max_intraday_filled_orders",
            "max_position_size",
            "allow_entry_in",
        ):
            return ""

        # hline → constant numeric series (interpret parity) + __drawings event.
        # Titles uniquified like Runtime interpret packaging (hline, hline_2, …).
        if func_name == "hline":
            price_expr = args[0] if args else "np.nan"
            title = "hline"
            if "title" in kwargs:
                title = self._literal_str(kwargs["title"], default="hline") or "hline"
            elif len(args) > 1 and args[1]:
                title = self._literal_str(args[1], default="hline") or "hline"
            title = self._unique_plot_title(title)
            entry = {"expr": price_expr, "title": title, "kind": "hline"}
            hline_attrs = self._collect_plot_attrs("hline", args, kwargs)
            if hline_attrs:
                entry["attrs"] = hline_attrs
            self.plots.append(entry)
            self._note_visual_series()
            idx = len(self.plots) - 1
            # Statement-form ``hline(price)`` is metadata + a float series.
            # Stay nopython when the price is proven numeric (no handle use).
            stmt = getattr(self, "_stmt_expr", False)
            price_ok = self._is_safe_numeric_expr(price_expr) or self._is_numeric_or_bool_literal(price_expr)
            if stmt and price_ok and not self.object_mode:
                draw_kwargs = dict(kwargs)
                draw_kwargs["title"] = repr(title)
                self._hline_fill_events.append(("hline", list(args), draw_kwargs))
                return f"plot_{idx}[__bar_idx] = {price_expr}"
            self.object_mode = True
            store_expr = price_expr if price_expr.startswith("safe_float(") else f"safe_float({price_expr})"
            # Stamp uniquified title onto the drawing event for consistent keys.
            draw_kwargs = dict(kwargs)
            draw_kwargs["title"] = repr(title)
            drawing = self._emit_drawing(func_name, args, draw_kwargs)
            return f"(plot_{idx}.__setitem__(__bar_idx, {store_expr}) or {drawing})"

        # fill(plot1, plot2, color=…, title=…) → series key (interpret parity) +
        # __drawings event. Per-bar color lives in the fill series (hex/rgba);
        # plot_meta.color is the fallback.
        if func_name == "fill":
            title = "fill"
            if "title" in kwargs:
                title = self._literal_str(kwargs["title"], default="fill") or "fill"
            elif len(args) > 3 and args[3]:
                title = self._literal_str(args[3], default="fill") or "fill"
            title = self._unique_plot_title(title)
            color_expr = "None"
            if "color" in kwargs:
                color_expr = kwargs["color"]
            elif len(args) > 2:
                color_expr = args[2]
            fill_attrs: dict[str, Any] = {}
            e1, e2 = self._resolve_fill_plot_titles(arg_nodes, node)
            if e1:
                fill_attrs["plot1"] = e1
            if e2:
                fill_attrs["plot2"] = e2
            color_raw = kwargs.get("color") or (args[2] if len(args) > 2 else None)
            folded_color = self._fold_const(color_raw) if color_raw else None
            if isinstance(folded_color, str) and folded_color.strip():
                fill_attrs["color"] = folded_color.strip()
            fill_entry: dict[str, Any] = {"expr": color_expr, "title": title, "kind": "fill"}
            if fill_attrs:
                fill_entry["attrs"] = fill_attrs
            self.plots.append(fill_entry)
            self._note_visual_series()
            # Statement-form titled fill is a NaN series key only (band color
            # lives in plot meta). No in-loop ``__drawings`` → stay nopython.
            if getattr(self, "_stmt_expr", False) and not self.object_mode:
                draw_kwargs = dict(kwargs)
                draw_kwargs["title"] = repr(title)
                self._hline_fill_events.append(("fill", list(args), draw_kwargs))
                return ""
            self.object_mode = True
            draw_kwargs = dict(kwargs)
            draw_kwargs["title"] = repr(title)
            return self._emit_drawing(func_name, args, draw_kwargs)

        if func_name == "plot":
            # Match Runtime interpret packaging: empty / missing title → plot_N
            # where N is the interpret capture index (includes prior visuals).
            fallback = f"plot_{self._visual_plot_i}"
            title = fallback
            if "title" in kwargs:
                extracted = self._literal_str(kwargs["title"], default="")
                if extracted:
                    title = extracted
            elif len(args) > 1:
                extracted = self._literal_str(args[1], default="")
                if extracted:
                    title = extracted
            title = self._unique_plot_title(title)
            series_expr = args[0] if args else "np.nan"
            # Non-numeric plot sources (UDT, hline handle, string, sequence, color)
            # must use safe cast and object mode so float64 stores never raise.
            needs_safe = not self._is_safe_numeric_expr(series_expr)
            if series_expr in self.scalar_vars:
                needs_safe = True
            # UDF call results may be None (missing return) — always coerce
            if re.search(r"\b[A-Za-z_][A-Za-z0-9_]*\s*\(", series_expr):
                bare = series_expr.split("(", 1)[0].strip()
                numeric_udfs = getattr(self, "func_returns_numeric", set())
                if (bare in self.user_funcs or bare in getattr(self, "func_name_map", {})) and bare not in numeric_udfs:
                    needs_safe = True
                # Also any non-numba call in object mode
                if (
                    self.object_mode
                    and not bare.startswith("numba_")
                    and bare
                    not in (
                        "safe_float",
                        "safe_int",
                        "safe_len",
                        "safe_period",
                        "float",
                        "int",
                        "bool",
                        "str",
                        "abs",
                        "min",
                        "max",
                        "sum",
                        "len",
                        "np",
                    )
                ):
                    needs_safe = True
            if series_expr.endswith("[__bar_idx]"):
                base = series_expr[: -len("[__bar_idx]")]
                if base.endswith("_arr"):
                    base_name = base[: -len("_arr")]
                    if base_name in self.string_series or base_name in self.udt_vars:
                        needs_safe = True
            if needs_safe and not series_expr.startswith("safe_float("):
                self.object_mode = True
                series_expr = f"safe_float({series_expr})"
            # Color is never the numeric plot source — keep hex/object as-is.
            color_expr = kwargs.get("color")
            if color_expr is None and len(args) > 2:
                color_expr = args[2]
            if color_expr and (color_expr.startswith("float(") or color_expr.startswith("safe_float(")):
                inner = color_expr[color_expr.find("(") + 1 : color_expr.rfind(")")]
                if inner and ("'#" in inner or '"#' in inner or inner.endswith("_arr[__bar_idx]")):
                    color_expr = inner
            plot_entry = {"expr": series_expr, "title": title, "color": color_expr}
            plot_attrs = self._collect_plot_attrs("plot", args, kwargs)
            if plot_attrs:
                plot_entry["attrs"] = plot_attrs
            self.plots.append(plot_entry)
            self._note_visual_series()
            idx = len(self.plots) - 1
            # Always return an *expression* (plot() may be assigned:
            # ``p = plot(x)``). Bare ``plot_i[i] = …`` is a statement and
            # produces ``p_arr[i] = plot_i[i] = …`` SyntaxError.
            if self.object_mode:
                val = series_expr if series_expr.startswith("safe_float(") else f"safe_float({series_expr})"
                return f"(plot_{idx}.__setitem__(__bar_idx, {val}) or plot_{idx}[__bar_idx])"
            return f"numba_store(plot_{idx}, __bar_idx, {series_expr})"

        if (
            func_name.startswith("label_set_")
            or func_name.startswith("line_set_")
            or func_name.startswith("box_set_")
            or func_name.startswith("polyline_set_")
            or func_name.startswith("table_set_")
            or func_name.startswith("table_cell_set")
            or func_name == "table_cell"
            or func_name.startswith("linefill_set_")
        ):
            self.object_mode = True
            emitted = self._emit_drawing_set(func_name, args, kwargs)
            # table.cell result is unused in most scripts; keep a truthy
            # expression so ``table.cell(...) and plot(...)`` stays valid.
            if func_name == "table_cell":
                return f"({emitted} or True)"
            return emitted
        # Drawing getters: line.get_price(id, x) / id.get_y1() / id.get_x2()
        _DRAW_GET_KEYS = {
            "get_x1": "x1",
            "get_y1": "y1",
            "get_x2": "x2",
            "get_y2": "y2",
            "get_left": "left",
            "get_right": "right",
            "get_top": "top",
            "get_bottom": "bottom",
            "get_price": "y2",  # default; specialized below
        }
        bare_get = func_name
        if func_name.startswith("line_get_"):
            bare_get = func_name[len("line_") :]
        elif func_name.startswith("label_get_"):
            bare_get = func_name[len("label_") :]
        elif func_name.startswith("box_get_"):
            bare_get = func_name[len("box_") :]
        if (
            bare_get in _DRAW_GET_KEYS
            or func_name.startswith("label_get_")
            or func_name.startswith("line_get_")
            or func_name.startswith("box_get_")
        ):
            self.object_mode = True
            if "text" in func_name or bare_get == "get_text":
                return "''"
            handle = args[0] if args else "None"
            if bare_get == "get_price" or func_name == "line_get_price":
                return (
                    f"(safe_float({handle}.get('y2', {handle}.get('y1', np.nan))) "
                    f"if isinstance({handle}, dict) else np.nan)"
                )
            key = _DRAW_GET_KEYS.get(bare_get)
            if key:
                return f"(safe_float({handle}.get({key!r}, np.nan)) if isinstance({handle}, dict) else np.nan)"
            return "np.nan"

        if func_name == "bgcolor":
            bg = self._emit_numeric_bgcolor(args, kwargs, arg_nodes)
            if bg is not None:
                return bg

        if func_name == "plotshape":
            shape = self._emit_numeric_plotshape(args, kwargs, arg_nodes)
            if shape is not None:
                return shape

        # Drawing surface → event list (object mode)
        if func_name in _DRAWING_FUNCS or (
            func_name.endswith("_new")
            and any(func_name.startswith(p) for p in ("label", "line", "box", "table", "polyline"))
        ):
            self.object_mode = True
            return self._emit_drawing(func_name, args, kwargs)

        if func_name.startswith("map_"):
            if func_name not in self.user_funcs and self._safe_ident(func_name) not in self.user_funcs:
                self.object_mode = True
                return self._emit_map(func_name, args, kwargs)

        # array.* / matrix.* → object mode stubs, *unless* a user UDF is named
        # array_*/matrix_* (e.g. ``array_set_divs(div_pointer, index)=>`` closes
        # over script-level arrays); user defs win over builtin stubs.
        if (
            (func_name.startswith("array_") or func_name.startswith("matrix_"))
            and func_name not in self.user_funcs
            and self._safe_ident(func_name) not in self.user_funcs
        ):
            self.object_mode = True
            return self._emit_array_or_matrix(func_name, args, kwargs)

        if func_name.startswith("console_"):
            # Expression-safe stubs: empty string produced ``__tup = `` SyntaxError
            # on multi-assign like ``[__T, __C] = console.init(20)``.
            self.object_mode = True
            if func_name in ("console_init", "init") or func_name.endswith("_init"):
                return "(None, None)"
            return "None"
        if func_name in ("log_info", "log_warning", "log_error"):
            return "None"

        if func_name in ("runtime_error", "runtime_error_code"):
            # Expression-safe: never emit bare ``raise`` (invalid inside ternary /
            # ``return raise …``). Literal ``runtime.error`` messages can use
            # the njit-safe helper and stay numeric; dynamic/string-heavy
            # messages keep object mode + the plain-Python helper.
            # No-arg runtime.error() → empty message (interpret parity).
            # Multi-arg must be forwarded whole: interpret's format_log_message
            # joins them ("a b"), and pine_raise(args[0]) dropped the tail.
            if len(args) > 1:
                self.object_mode = True
                return f"pine_raise({', '.join(args)})"
            msg = args[0] if args else repr("")
            if func_name == "runtime_error" and self._is_quoted_string_expr(msg):
                return f"pine_raise_njit({msg})"
            self.object_mode = True
            return f"pine_raise({msg})"

        if func_name == "color_from_gradient":
            # color.from_gradient(value, bottom, top, bottom_color, top_color)
            # Weak stub: pick top/bottom color by midpoint (enough for plot colors)
            self.object_mode = True
            if len(args) >= 5:
                return (
                    f"({args[4]} if safe_float({args[0]}) > "
                    f"(safe_float({args[1]}) + safe_float({args[2]})) / 2.0 else {args[3]})"
                )
            if len(args) >= 4:
                return args[3]
            return repr("#000000")
        if func_name in ("color_new", "color"):
            # color.new(base, transp) / v3-v4 color(base, transp).
            # Literal colors are metadata only in numeric plot/fill/hline
            # argument positions (see _fold_literal_color). Everywhere else
            # keep the legacy object-mode runtime helper.
            if not self._fold_literal_color:
                self.object_mode = True
                if not args:
                    return repr("#000000")
                transp = kwargs.get("transp")
                if transp is None and len(args) > 1:
                    transp = args[1]
                if transp is None:
                    return args[0]
                return f"pine_color_new({args[0]}, {transp})"
            base = args[0] if args else kwargs.get("color")
            if base is None:
                return repr("#000000")
            transp = kwargs.get("transp")
            if transp is None and len(args) > 1:
                transp = args[1]
            base_val = self._fold_const(base)
            # Legacy one-arg form: color.new("#RRGGBBAA") / color("#...")
            # returned the argument unchanged. Keep that text (do not
            # renormalize alpha through pine_color_new).
            if base_val is not None and transp is None:
                return repr(base_val)
            transp_val = self._fold_const(transp) if transp is not None else None
            if base_val is not None and transp_val is not None:
                try:
                    from pynescript.compiler.numba_builtins import pine_color_new

                    folded = pine_color_new(base_val, transp_val)
                except Exception:
                    folded = None
                if isinstance(folded, str):
                    return repr(folded)
            self.object_mode = True
            if transp is None:
                return base
            return f"pine_color_new({base}, {transp})"

        if func_name in ("time", "time_close"):
            return self._emit_time_or_close(func_name, args, kwargs)
        if func_name == "timeframe_from_seconds":
            self.object_mode = True
            seconds = args[0] if args else kwargs.get("seconds", "np.nan")
            return f"chart_timeframe_from_seconds({seconds})"
        if func_name == "timeframe_change":
            tf_expr = args[0] if args else repr("D")
            # Bare D/W/M resolve on the exchange calendar (tz-aware Python),
            # which Numba cannot express — route them through object mode so
            # both hosts share timeframe_period_changed. All other frames
            # keep the nopython fixed-bucket fast path.
            s = (tf_expr or "").strip()
            inner = s[1:-1] if len(s) >= 2 and s[0] == s[-1] and s[0] in {"'", '"'} else None
            if inner is not None:
                try:
                    from pynescript.ast.evaluator.builtins.timeframe import timeframe_is_calendar_tf

                    if timeframe_is_calendar_tf(inner):
                        self.object_mode = True
                        return f"timeframe_change_at(time_arr, __bar_idx, {tf_expr}, chart_timezone())"
                except Exception:
                    pass
            bucket = self._compile_tf_bucket_ms(tf_expr)
            if bucket is not None:
                return f"numba_timeframe_change(time_arr, __bar_idx, {bucket})"
            self.object_mode = True
            return f"timeframe_change_at(time_arr, __bar_idx, {tf_expr}, chart_timezone())"
        if func_name == "timestamp":
            # Real UTC ms from components (or string → na on compile path).
            # Year-first: timestamp(y, m, d[, h, mi, s]); timezone-first skipped.
            if len(args) >= 3:
                # Leading timezone string form: timestamp("GMT", y, m, d, …)
                # Detect stringy first arg → drop it (UTC stub).
                a = list(args)
                a0 = a[0].strip() if a else ""
                if (
                    len(a) >= 4
                    and len(a0) >= 2
                    and (
                        (a0[0] == a0[-1] == "'")
                        or (a0[0] == a0[-1] == '"')
                        or "timezone" in a0
                        or a0.startswith("str(")
                    )
                ):
                    a = a[1:]
                if len(a) >= 3:
                    y, m, d = a[0], a[1], a[2]
                    h = a[3] if len(a) > 3 else "0.0"
                    mi = a[4] if len(a) > 4 else "0.0"
                    s = a[5] if len(a) > 5 else "0.0"
                    return f"numba_timestamp({y}, {m}, {d}, {h}, {mi}, {s})"
            if len(args) == 1:
                # Single numeric ms passthrough; strings → na
                return f"safe_float({args[0]})"
            return "np.nan"

        if func_name in ("alertcondition", "alert"):
            return self._emit_alert_call(func_name, args, kwargs)

        # UDF calls win over bare TA aliases (sma, …) and bare math (max/min/abs).
        # ``round`` / ``int`` / ``len`` are also Python builtins — the def is
        # ``round_`` but the Pine call is still ``round(...)``.
        if func_name in self.user_funcs or self._safe_ident(func_name) in self.user_funcs:
            # Method form ``obj.f()`` on a zero-arg free UDF is not Pine method
            # syntax — treat as unknown library/UDT method (no-op stub).
            if method_src is not None and self._udf_formal_count(func_name) == 0:
                self.object_mode = True
                return "None"
            return self._emit_user_func_call(func_name, args, kwargs, arg_nodes=arg_nodes)

        # table.cell is emitted as a set mutation above; leftover table.*
        # mutators stay expression-safe no-ops (table_new already in drawing path).
        if func_name in (
            "table_cell_set",
            "table_merge_cells",
            "table_clear",
            "table_delete",
            "table_set_position",
            "table_set_bgcolor",
            "table_set_border_color",
            "table_set_border_width",
            "table_set_frame_color",
            "table_set_frame_width",
        ):
            self.object_mode = True
            return "True"

        # str.* / tostring
        if func_name == "str_split":
            # Use helper: Pine empty sep splits to chars; Python str.split("") raises.
            self.object_mode = True
            if len(args) >= 2:
                return f"str_split({args[0]}, {args[1]})"
            if args:
                return f"str_split({args[0]})"
            return "[]"
        if func_name in ("sequence_from_series",) or func_name.endswith("_sequence_from_series"):
            self.object_mode = True
            # sequence_from_series(src, length?, shift?, direction?)
            a0 = args[0] if args else "close_arr"
            a1 = args[1] if len(args) > 1 else "None"
            a2 = args[2] if len(args) > 2 else "0"
            a3 = args[3] if len(args) > 3 else "True"
            return f"sequence_from_series({a0}, {a1}, {a2}, {a3}, __bar_idx)"
        if func_name in ("str_tostring", "tostring"):
            self.object_mode = True
            return f"str({args[0]})" if args else "''"
        if func_name == "str_format":
            self.object_mode = True
            if not args:
                return "''"
            rest = ", ".join(args[1:])
            if rest:
                return f"pine_str_format({args[0]}, {rest})"
            return f"pine_str_format({args[0]})"
        if func_name == "str_length":
            self.object_mode = True
            return f"len(str({args[0]}))" if args else "0"
        if func_name == "str_contains":
            self.object_mode = True
            if len(args) >= 2:
                return f"(str({args[1]}) in str({args[0]}))"
            return "False"
        if func_name == "str_startswith":
            self.object_mode = True
            if len(args) >= 2:
                return f"str({args[0]}).startswith(str({args[1]}))"
            return "False"
        if func_name == "str_endswith":
            self.object_mode = True
            if len(args) >= 2:
                return f"str({args[0]}).endswith(str({args[1]}))"
            return "False"
        if func_name in ("str_replace_all", "str_replace"):
            self.object_mode = True
            if len(args) >= 3:
                return f"str({args[0]}).replace(str({args[1]}), str({args[2]}))"
            return f"str({args[0]})" if args else "''"
        if func_name == "str_lower":
            self.object_mode = True
            return f"str({args[0]}).lower()" if args else "''"
        if func_name == "str_upper":
            self.object_mode = True
            return f"str({args[0]}).upper()" if args else "''"
        if func_name == "str_trim":
            self.object_mode = True
            return f"str({args[0]}).strip()" if args else "''"
        if func_name == "str_repeat":
            self.object_mode = True
            if len(args) >= 2:
                return f"(str({args[0]}) * int({args[1]}))"
            return "''"
        if func_name == "str_format_time":
            # str.format_time(time, format, timezone?) — stub empty / simple str
            self.object_mode = True
            if args:
                return f"str({args[0]})"
            return "''"
        if func_name in ("str_tonumber", "tonumber"):
            self.object_mode = True
            if not args:
                return "np.nan"
            return f"safe_tonumber({args[0]})"
        if func_name in ("str_substring", "substring"):
            self.object_mode = True
            if not args:
                return "''"
            s = f"str({args[0]})"
            if len(args) >= 3:
                return f"({s}[int(safe_int({args[1]})):int(safe_int({args[2]}))])"
            if len(args) >= 2:
                return f"({s}[int(safe_int({args[1]})):])"
            return s
        if func_name in ("str_pos", "pos"):
            # str.pos(source, str) → index or na (-1 Pine → we use -1; callers +1)
            self.object_mode = True
            if len(args) >= 2:
                return f"(str({args[0]}).find(str({args[1]})) if str({args[1]}) in str({args[0]}) else -1)"
            return "-1"
        if func_name in ("str_startswith", "startswith"):
            self.object_mode = True
            if len(args) >= 2:
                return f"str({args[0]}).startswith(str({args[1]}))"
            return "False"
        if func_name in ("str_endswith", "endswith"):
            self.object_mode = True
            if len(args) >= 2:
                return f"str({args[0]}).endswith(str({args[1]}))"
            return "False"
        # Library ArrayExtension / Random / activation helpers (stubs)
        if func_name == "sequence_from_series":
            self.object_mode = True
            # sequence_from_series(src, length?, …) → list of recent values
            src = args[0] if args else "close_arr[__bar_idx]"
            length = args[1] if len(args) > 1 else kwargs.get("length", "100")
            base = src[: -len("[__bar_idx]")] if src.endswith("[__bar_idx]") else src
            if self._is_series_arr_expr(base) or base.endswith("_arr"):
                return f"(list({base}[max(0, __bar_idx - int({length}) + 1):__bar_idx + 1]))"
            return f"([{src}] * max(1, int({length})))"
        if func_name == "sequence_float":
            self.object_mode = True
            # sequence_float(start, stop, step) or (agen, start, stop, step)
            a = args
            if len(a) >= 4:
                start, stop, step = a[1], a[2], a[3]
            elif len(a) >= 3:
                start, stop, step = a[0], a[1], a[2]
            else:
                start, stop, step = "0.0", "1.0", "0.1"
            return f"(list(np.arange(float({start}), float({stop}) + float({step}) * 0.5, float({step}))))"
        if func_name in ("index_2d_to_1d", "index_1d_to_2d"):
            self.object_mode = True
            # index_2d_to_1d(dim_x, dim_y, ix, iy) — row-major
            a = args
            # Drop leading None library alias if present
            if a and a[0] in ("None", "ae"):
                a = a[1:]
            if func_name == "index_2d_to_1d" and len(a) >= 4:
                # dim_x, dim_y, index_x, index_y → index_x * dim_y + index_y
                return f"(int({a[2]}) * int({a[1]}) + int({a[3]}))"
            if func_name == "index_2d_to_1d" and len(a) >= 3:
                return f"(int({a[1]}) * int({a[0]}) + int({a[2]}))"
            return "0"
        if func_name == "function":
            # Only MLActivationFunctions: ``activation.function(value=…, name=…)``.
            # Other imported ``*.function(...)`` (zigzag.function(method, x, y))
            # must not wrap string/color/UDT args in ``float()``.
            kw = kwargs or {}
            val = kw.get("value")
            name = kw.get("name")
            if val is None and args:
                val = args[0]
            if name is None and len(args) > 1:
                name = args[1]
            named_act = "value" in kw or "name" in kw
            positional_act = not named_act and val is not None and len(args) <= 2 and self._is_safe_numeric_expr(val)
            if named_act or positional_act:
                self.object_mode = True
                if val is None:
                    val = "0.0"
                if name is None:
                    name = repr("sigmoid")
                return (
                    f"((1.0 / (1.0 + np.exp(-safe_float({val})))) "
                    f"if str({name}) in ('sigmoid', 'logistic') "
                    f"else (max(0.0, safe_float({val})) if str({name}) == 'relu' "
                    f"else safe_float({val})))"
                )
            # Non-activation ``*.function`` falls through to the library stub.

        # timeframe.in_seconds(...)
        if func_name == "timeframe_in_seconds":
            tf_expr = args[0] if args else kwargs.get("timeframe")
            s = (tf_expr or "").strip()
            inner = s[1:-1] if len(s) >= 2 and s[0] == s[-1] and s[0] in {"'", '"'} else None
            if inner:
                # Literal frame folds to a constant, so nopython stays available.
                try:
                    from pynescript.ast.evaluator.builtins.timeframe import timeframe_in_seconds

                    return repr(float(timeframe_in_seconds(inner)))
                except ValueError:
                    pass
            self.object_mode = True
            return f"chart_timeframe_in_seconds({tf_expr or ''})"

        # bare v3 security(...) / request.security — same-symbol allowlisted
        # HTF resample (OHLCV / offset / simple ta.*) via object-mode helpers;
        # same-TF / LTF simple OHLCV still passthrough. Complex expressions
        # (UDFs, nested ta.*, year_sum, …) would invent chart series as
        # foreign-symbol data (e.g. dividend_yield close-as-dividend). Emit na.
        # Foreign tickers with simple ``close`` (CVI UPVOL/DNVOL) also invent
        # chart-close as advance/decline volume — require chart-symbol identity.
        if func_name in (
            "security",
            "request_security",
            "request_security_lower_tf",
            "request_seed",
        ):
            if func_name in ("security", "request_security"):
                htf = self._emit_chart_htf_security(node, args, kwargs)
                if htf is not None:
                    return htf
            sym = args[0] if args else ""
            expr = args[2] if len(args) >= 3 else kwargs.get("expression", "close_arr[__bar_idx]")
            if self._is_heikinashi_security_symbol(sym) and self._is_simple_security_expr(expr):
                self._ensure_heikinashi_arrays()
                return self._map_ohlcv_expr_to_heikinashi(expr)
            if self._is_chart_security_symbol(sym) and self._is_simple_security_expr(expr):
                return expr
            # UDT / object handle: keep the handle (passthrough stub). Never
            # store float na into a typed UDT series (``requestedInfo.prices``).
            if func_name in ("security", "request_security") and self._security_expr_is_udt(node, expr):
                self.object_mode = True
                return expr
            return "np.nan"

        # Other request.* APIs — numeric NaN stub (no invent; interpret uses mocks)
        if func_name == "request_footprint":
            self.object_mode = True
            return "{'__type__': 'footprint'}"
        if func_name.startswith("request_"):
            self.object_mode = True
            return "np.nan"

        if func_name.startswith("footprint_"):
            self.object_mode = True
            attr = func_name[len("footprint_") :]
            if attr == "rows":
                return "[]"
            if attr in ("get_row_by_price", "poc", "vah", "val"):
                return "{'__type__': 'volume_row'}"
            return "0.0"
        if func_name.startswith("volume_row_"):
            self.object_mode = True
            if "has_" in func_name:
                return "False"
            return "0.0"

        # Calendar / time extractors (optional time argument; else bar open)
        _cal_fn = {
            "year": 0,
            "month": 1,
            "dayofmonth": 2,
            "hour": 3,
            "minute": 4,
            "second": 5,
            "dayofweek": 6,
        }
        if func_name in _cal_fn:
            src = args[0] if args else "time_arr[__bar_idx]"
            return f"numba_utc_parts({src})[{_cal_fn[func_name]}]"
        if func_name == "dayofyear":
            src = args[0] if args else "time_arr[__bar_idx]"
            return f"numba_dayofyear({src})"

        # Bare v3/v4 TA aliases (sma, ema, …) → ta_* so one handler path.
        # Prefer user-defined functions when the same name is declared (e.g. custom sma).
        _BARE_TA = {
            "sma": "ta_sma",
            "ema": "ta_ema",
            "rsi": "ta_rsi",
            "rma": "ta_rma",
            "highest": "ta_highest",
            "lowest": "ta_lowest",
            "stdev": "ta_stdev",
            "dev": "ta_dev",
            "change": "ta_change",
            "atr": "ta_atr",
            "dmi": "ta_dmi",
            "adx": "ta_adx",
            "supertrend": "ta_supertrend",
            "crossover": "ta_crossover",
            "crossunder": "ta_crossunder",
            "cross": "ta_cross",
            "pivothigh": "ta_pivothigh",
            "pivotlow": "ta_pivotlow",
            "valuewhen": "ta_valuewhen",
            "stoch": "ta_stoch",
            "cci": "ta_cci",
            "vwap": "ta_vwap",
            "tr": "ta_tr",
            "sar": "ta_sar",
            "cum": "ta_cum",
            "sum": "ta_sum",
            "correlation": "ta_correlation",
            "percentile_nearest_rank": "ta_percentile_nearest_rank",
            "barssince": "ta_barssince",
            "linreg": "ta_linreg",
            "rci": "ta_rci",
            "vwma": "ta_vwma",
            "mfi": "ta_mfi",
            "rising": "ta_rising",
            "falling": "ta_falling",
            "highestbars": "ta_highestbars",
            "lowestbars": "ta_lowestbars",
            "percentrank": "ta_percentrank",
            "obv": "ta_obv",
            "nvi": "ta_nvi",
            "pvi": "ta_pvi",
            "wma": "ta_wma",
            "roc": "ta_roc",
            "mom": "ta_mom",
            "variance": "ta_variance",
            "alma": "ta_alma",
            "hma": "ta_hma",
            "tsi": "ta_tsi",
            "macd": "ta_macd",
            "bb": "ta_bb",
            "bbw": "ta_bbw",
            "kc": "ta_kc",
            "median": "ta_median",
            "wpr": "ta_wpr",
            "cmo": "ta_cmo",
            "dema": "ta_dema",
            "tema": "ta_tema",
            "swma": "ta_swma",
            "kama": "ta_kama",
            "cmf": "ta_cmf",
            "stochrsi": "ta_stochrsi",
            "willr": "ta_wpr",
            "uo": "ta_uo",
            "accdist": "ta_accdist",
            "pvt": "ta_pvt",
            "vpt": "ta_pvt",
            "ao": "ta_ao",
            "aroon": "ta_aroon",
            "wad": "ta_wad",
            "iii": "ta_iii",
            "wvad": "ta_wvad",
        }
        if func_name in _BARE_TA and func_name not in self.user_funcs:
            func_name = _BARE_TA[func_name]

        def _arr(expr: str) -> str:
            """Strip trailing bar index or materialize non-array TA sources."""
            return self._materialize_series_source(expr)

        def _is_series_arr(expr: str) -> bool:
            return self._is_series_arr_expr(expr)

        if func_name == "ta_sma":
            if not args:
                return "np.nan"
            period = kwargs.get("length", args[1] if len(args) > 1 else "14")
            st = self._alloc_fixed_state("sma", 2)
            return f"numba_sma_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "ta_ema":
            if not args:
                return "np.nan"
            period = kwargs.get("length", args[1] if len(args) > 1 else "14")
            st = self._alloc_fixed_state("ema", 2)
            return f"numba_ema_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "ta_rma":
            if not args:
                return "np.nan"
            period = kwargs.get("length", args[1] if len(args) > 1 else "14")
            st = self._alloc_fixed_state("rma", 2)
            return f"numba_rma_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "ta_wma":
            if not args:
                return "np.nan"
            period = kwargs.get("length", args[1] if len(args) > 1 else "14")
            st = self._alloc_fixed_state("wma", 3)
            return f"numba_wma_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "ta_rsi":
            if not args:
                return "np.nan"
            period = kwargs.get("length", args[1] if len(args) > 1 else "14")
            st = self._alloc_fixed_state("rsi", 3)
            return f"numba_rsi_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "ta_highest":
            # ta.highest(source, length) or ta.highest(length) → high source
            st = self._alloc_fixed_state("hh", 3)
            if len(args) >= 2:
                period = kwargs.get("length", args[1])
                return f"numba_highest_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
            if len(args) == 1:
                return f"numba_highest_inc(high_arr, int({args[0]}), __bar_idx, {st})"
            period = kwargs.get("length", "14")
            return f"numba_highest_inc(high_arr, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "ta_lowest":
            # ta.lowest(source, length) or ta.lowest(length) → low source
            st = self._alloc_fixed_state("ll", 3)
            if len(args) >= 2:
                period = kwargs.get("length", args[1])
                return f"numba_lowest_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
            if len(args) == 1:
                return f"numba_lowest_inc(low_arr, int({args[0]}), __bar_idx, {st})"
            period = kwargs.get("length", "14")
            return f"numba_lowest_inc(low_arr, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "ta_stdev":
            if not args:
                return "np.nan"
            period = kwargs.get("length", args[1] if len(args) > 1 else "14")
            st = self._alloc_fixed_state("stdev", 3)
            return f"numba_stdev_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "ta_change":
            if not args:
                return "np.nan"
            length = kwargs.get("length", args[1] if len(args) > 1 else "1")
            return f"numba_change({_arr(args[0])}, {length}, __bar_idx)"
        if func_name == "ta_mom":
            # ta.mom(source, length) ≡ source - source[length] (same as change)
            if not args:
                return "np.nan"
            length = kwargs.get("length", args[1] if len(args) > 1 else "1")
            return f"numba_change({_arr(args[0])}, {length}, __bar_idx)"
        if func_name == "ta_dmi":
            # ta.dmi(diLength, adxSmoothing) → (+DI, -DI, ADX); legacy 4-arg OHLC
            st = self._alloc_fixed_state("dmi", 40)
            if len(args) >= 4 and _is_series_arr(args[0]):
                di_len = self._emit_period(args[3])
                return (
                    f"numba_dmi_inc({_arr(args[0])}, {_arr(args[1])}, {_arr(args[2])}, "
                    f"{di_len}, {di_len}, __bar_idx, {st})"
                )
            if len(args) >= 2:
                di_len = kwargs.get("diLength", args[0])
                adx_s = kwargs.get("adxSmoothing", args[1])
                return (
                    f"numba_dmi_inc(high_arr, low_arr, close_arr, "
                    f"{self._emit_period(di_len)}, {self._emit_period(adx_s)}, __bar_idx, {st})"
                )
            if len(args) == 1:
                di_len = self._emit_period(args[0])
                return f"numba_dmi_inc(high_arr, low_arr, close_arr, {di_len}, {di_len}, __bar_idx, {st})"
            return f"numba_dmi_inc(high_arr, low_arr, close_arr, 14, 14, __bar_idx, {st})"
        if func_name == "ta_adx":
            # ta.adx(length) / ta.adx(diLength, adxSmoothing) / legacy 4-arg
            st = self._alloc_fixed_state("adx", 22)
            if len(args) >= 4 and _is_series_arr(args[0]):
                return (
                    f"numba_adx_inc({_arr(args[0])}, {_arr(args[1])}, {_arr(args[2])}, int({args[3]}), __bar_idx, {st})"
                )
            if len(args) >= 2 and not _is_series_arr(args[0]):
                # diLength, adxSmoothing — ADX period is adxSmoothing (interpret)
                adx_len = kwargs.get("adxSmoothing", args[1])
                return f"numba_adx_inc(high_arr, low_arr, close_arr, {self._emit_period(adx_len)}, __bar_idx, {st})"
            if len(args) == 1:
                return f"numba_adx_inc(high_arr, low_arr, close_arr, {self._emit_period(args[0])}, __bar_idx, {st})"
            length = kwargs.get("length", "14")
            return f"numba_adx_inc(high_arr, low_arr, close_arr, {self._emit_period(length)}, __bar_idx, {st})"
        if func_name == "ta_supertrend":
            # ta.supertrend(factor, atrPeriod) → (value, direction); simplified oracle
            st = self._alloc_fixed_state("st", 2)
            if len(args) >= 4 and _is_series_arr(args[0]):
                # legacy (high, low, length, multiplier)
                factor = args[3]
                atr_p = args[2]
                return (
                    f"numba_supertrend_inc({_arr(args[0])}, {_arr(args[1])}, close_arr, "
                    f"float({factor}), {self._emit_period(atr_p)}, __bar_idx, {st})"
                )
            if len(args) >= 2:
                factor = kwargs.get("factor", args[0])
                atr_p = kwargs.get("atrPeriod", args[1])
                return (
                    f"numba_supertrend_inc(high_arr, low_arr, close_arr, "
                    f"float({factor}), {self._emit_period(atr_p)}, __bar_idx, {st})"
                )
            return f"numba_supertrend_inc(high_arr, low_arr, close_arr, 3.0, 10, __bar_idx, {st})"
        if func_name == "ta_atr":
            # ta.atr(length) uses high/low/close from chart arrays
            length = kwargs.get("length", args[0] if args else "14")
            st = self._alloc_fixed_state("atr", 2)
            if len(args) >= 4:
                # legacy ta.atr(high, low, close, length)
                return (
                    f"numba_atr_inc({_arr(args[0])}, {_arr(args[1])}, {_arr(args[2])}, int({args[3]}), __bar_idx, {st})"
                )
            return f"numba_atr_inc(high_arr, low_arr, close_arr, {self._emit_period(length)}, __bar_idx, {st})"
        if func_name == "ta_kc":
            # ta.kc(source, length, mult) → (middle, upper, lower); ATR from chart H/L/C
            # Legacy: ta.kc(high, low, close, length) mult defaults to 1
            st = self._alloc_fixed_state("kc", 4)
            if len(args) >= 4 and _is_series_arr(args[0]) and _is_series_arr(args[1]):
                length = kwargs.get("length", args[3] if len(args) > 3 else "20")
                mult = kwargs.get("mult", args[4] if len(args) > 4 else "1.0")
                return (
                    f"numba_kc_inc({_arr(args[2])}, {_arr(args[0])}, {_arr(args[1])}, "
                    f"{_arr(args[2])}, {self._emit_period(length)}, float({mult}), __bar_idx, {st})"
                )
            if len(args) >= 3:
                src, length, mult = args[0], args[1], args[2]
            elif len(args) == 2:
                src, length, mult = "close_arr[__bar_idx]", args[0], args[1]
            else:
                src, length, mult = "close_arr[__bar_idx]", "20", "1.0"
            return (
                f"numba_kc_inc({_arr(src)}, high_arr, low_arr, close_arr, "
                f"{self._emit_period(length)}, float({mult}), __bar_idx, {st})"
            )
        if func_name == "ta_bb":
            # ta.bb(source, length, mult) or ta.bb(length, mult)
            if len(args) >= 3:
                src, length, mult = args[0], args[1], args[2]
            elif len(args) == 2:
                src, length, mult = "close_arr[__bar_idx]", args[0], args[1]
            else:
                src, length, mult = "close_arr[__bar_idx]", "20", "2.0"
            st = self._alloc_fixed_state("bb", 3)
            return f"numba_bb_inc({_arr(src)}, {self._emit_period(length)}, float({mult}), __bar_idx, {st})"
        if func_name == "ta_bbw":
            # ta.bbw(source, length, mult) or ta.bbw(length, mult) → (upper-lower)/mid
            if len(args) >= 3:
                src, length, mult = args[0], args[1], args[2]
            elif len(args) == 2:
                src, length, mult = "close_arr[__bar_idx]", args[0], args[1]
            else:
                src, length, mult = "close_arr[__bar_idx]", "20", "2.0"
            st = self._alloc_fixed_state("bbw", 3)
            return f"numba_bbw_inc({_arr(src)}, {self._emit_period(length)}, float({mult}), __bar_idx, {st})"
        if func_name == "ta_median":
            # ta.median(source, length) or ta.median(length) on close
            if len(args) >= 2:
                src, period_e = _arr(args[0]), self._emit_period(args[1])
            elif args and not _is_series_arr(args[0]):
                src, period_e = "close_arr", self._emit_period(args[0])
            elif args:
                src, period_e = _arr(args[0]), "14"
            else:
                return "np.nan"
            n = self._const_positive_int(period_e)
            if n is not None:
                st = self._alloc_fixed_state("median", n)
                return f"numba_median_inc({src}, {n}, __bar_idx, {st})"
            return f"numba_median({src}, {period_e}, __bar_idx)"
        if func_name in ("ta_wpr", "ta_willr"):
            # ta.wpr / ta.willr(length) | ta.wpr(high, low, close, length)
            if len(args) >= 4 and _is_series_arr(args[0]):
                return f"numba_wpr({_arr(args[0])}, {_arr(args[1])}, {_arr(args[2])}, int({args[3]}), __bar_idx)"
            length = args[0] if args else "14"
            return f"numba_wpr(high_arr, low_arr, close_arr, {self._emit_period(length)}, __bar_idx)"
        if func_name == "ta_uo":
            # ta.uo(short, mid, long) — chart high/low/close
            if len(args) < 3:
                return "np.nan"
            return (
                f"numba_uo(high_arr, low_arr, close_arr, {self._emit_period(args[0])}, "
                f"{self._emit_period(args[1])}, {self._emit_period(args[2])}, __bar_idx)"
            )
        if func_name == "ta_cmo":
            # ta.cmo(source, length) or ta.cmo(length) on close
            if len(args) >= 2:
                src, period_e = _arr(args[0]), self._emit_period(args[1])
            elif args and not _is_series_arr(args[0]):
                src, period_e = "close_arr", self._emit_period(args[0])
            elif args:
                src, period_e = _arr(args[0]), "14"
            else:
                return "np.nan"
            n = self._const_positive_int(period_e)
            if n is not None:
                st = self._alloc_fixed_state("cmo", 3)
                return f"numba_cmo_inc({src}, {n}, __bar_idx, {st})"
            return f"numba_cmo({src}, {period_e}, __bar_idx)"
        if func_name == "ta_macd":
            # ta.macd(source, fast, slow, signal)
            src = args[0] if args else "close_arr[__bar_idx]"
            fast = args[1] if len(args) > 1 else "12"
            slow = args[2] if len(args) > 2 else "26"
            signal = args[3] if len(args) > 3 else "9"
            st = self._alloc_fixed_state("macd", 6)
            return f"numba_macd_inc({_arr(src)}, int({fast}), int({slow}), int({signal}), __bar_idx, {st})"

        def _is_scalar_const(expr: str) -> bool:
            e = expr.strip()
            if e in ("True", "False", "None", "np.nan", "np.pi", "np.e"):
                return True
            return bool(re.fullmatch(r"[-+]?(\d+\.?\d*|\d*\.\d+)([eE][-+]?\d+)?", e))

        def _cross_pair(a_expr: str, b_expr: str, *, under: bool = False) -> str:
            """Series-vs-series or series-vs-scalar crossover/under."""
            a = _arr(a_expr) if a_expr else "close_arr"
            b_raw = b_expr if b_expr else "0.0"
            fn = "numba_crossunder" if under else "numba_crossover"
            fn_s = f"{fn}_scalar"

            def _level(e: str) -> str:
                # Object-mode level may be Pine na (None — e.g. a security-tuple
                # stub) — na_num guards ``float(None)``. njit numeric levels are
                # never None so the bare float() cast stays nopython-safe.
                return f"na_num({e})" if self.object_mode else f"float({e})"

            if _is_scalar_const(b_raw):
                return f"{fn_s}({a}, {_level(b_raw)}, __bar_idx)"
            # Materialized expr (numba_store_src) or pure array → series path
            b = _arr(b_raw)
            if (
                b.endswith("_arr")
                or b
                in (
                    "open_arr",
                    "high_arr",
                    "low_arr",
                    "close_arr",
                    "vol_arr",
                    "time_arr",
                )
                or b.startswith("numba_store_src(")
            ):
                return f"{fn}({a}, {b}, __bar_idx)"
            # Last resort: treat as scalar (bool/int expressions)
            return f"{fn_s}({a}, {_level(b_raw)}, __bar_idx)"

        if func_name == "ta_crossover":
            return _cross_pair(
                args[0] if args else "close_arr",
                args[1] if len(args) > 1 else "0.0",
                under=False,
            )
        if func_name == "ta_crossunder":
            return _cross_pair(
                args[0] if args else "close_arr",
                args[1] if len(args) > 1 else "0.0",
                under=True,
            )
        if func_name == "ta_cross":
            a0 = args[0] if args else "close_arr"
            b0 = args[1] if len(args) > 1 else "0.0"
            return f"({_cross_pair(a0, b0, under=False)} or {_cross_pair(a0, b0, under=True)})"
        if func_name == "ta_tr":
            # ta.tr() / ta.tr(handle_na) — chart high/low/close.
            if len(args) >= 3 and _is_series_arr(args[0]):
                return f"numba_tr({_arr(args[0])}, {_arr(args[1])}, {_arr(args[2])}, __bar_idx)"
            handle = "True" if len(args) == 1 and args[0] == "True" else "False"
            return f"numba_tr(high_arr, low_arr, close_arr, __bar_idx, {handle})"
        if func_name == "ta_cum":
            src = args[0] if args else "close_arr[__bar_idx]"
            if _is_series_arr(src):
                st = self._alloc_fixed_state("cum", 2)
                return f"numba_cum_inc({_arr(src)}, __bar_idx, {st})"
            # Expression / ternary: accumulate scalar-at-bar into synthetic series.
            # (numba_cum needs a full array; global _arr strip is unsafe on compounds.)
            sid = f"__cum{self._expr_cum_i}_arr"
            self._expr_cum_i += 1
            self.arrays.add(sid)
            return f"numba_cum_expr({sid}, safe_float({src}), __bar_idx)"
        if func_name == "ta_sum":
            # ta.sum(source, length) == rolling sum over length bars
            if not args:
                return "np.nan"
            period = kwargs.get("length", args[1] if len(args) > 1 else "14")
            st = self._alloc_fixed_state("sum", 2)
            return f"numba_sum_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "ta_dev":
            # Mean absolute deviation from SMA
            if not args:
                return "np.nan"
            period = kwargs.get("length", args[1] if len(args) > 1 else "14")
            st = self._alloc_fixed_state("dev", 2)
            return f"numba_dev_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "ta_variance":
            # Sample variance (n-1) — stdev**2
            if not args:
                return "np.nan"
            period = kwargs.get("length", args[1] if len(args) > 1 else "14")
            st = self._alloc_fixed_state("var", 3)
            return f"numba_variance_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "ta_correlation":
            # ta.correlation(source1, source2, length) Pearson
            st = self._alloc_fixed_state("corr", 6)
            if len(args) >= 3:
                return f"numba_correlation_inc({_arr(args[0])}, {_arr(args[1])}, int({args[2]}), __bar_idx, {st})"
            if len(args) == 2:
                return f"numba_correlation_inc({_arr(args[0])}, close_arr, int({args[1]}), __bar_idx, {st})"
            return "np.nan"
        if func_name == "ta_alma":
            # ta.alma(source, length, offset=0.85, sigma=6)
            # Const length → weight-precompute alma_inc; else full numba_alma.
            if not args:
                return "np.nan"
            src = args[0]
            length = args[1] if len(args) > 1 else "9"
            offset = args[2] if len(args) > 2 else "0.85"
            sigma = args[3] if len(args) > 3 else "6.0"
            length_c = self._try_nonneg_int_const(str(length).strip())
            if length_c is not None and length_c > 0:
                st = self._alloc_fixed_state("alma", 2 + length_c)
                return f"numba_alma_inc({_arr(src)}, {length_c}, float({offset}), float({sigma}), __bar_idx, {st})"
            return f"numba_alma({_arr(src)}, {self._emit_period(length)}, float({offset}), float({sigma}), __bar_idx)"
        if func_name == "ta_hma":
            # ta.hma(source, length) — multi-stage incremental WMA + raw series
            if not args:
                return "np.nan"
            st = self._alloc_fixed_state("hma", 7)
            raw = f"__hma_raw{self._ta_state_i}_arr"
            self._ta_state_i += 1
            self.arrays.add(raw)
            if len(args) >= 2:
                return f"numba_hma_inc({_arr(args[0])}, int({args[1]}), __bar_idx, {st}, {raw})"
            if not _is_series_arr(args[0]):
                return f"numba_hma_inc(close_arr, int({args[0]}), __bar_idx, {st}, {raw})"
            return f"numba_hma_inc({_arr(args[0])}, 9, __bar_idx, {st}, {raw})"
        if func_name == "ta_dema":
            # ta.dema(source, length) — nested EMA + e1 intermediate series
            if not args:
                return "np.nan"
            st = self._alloc_fixed_state("dema", 3)
            e1 = f"__dema_e1{self._ta_state_i}_arr"
            self._ta_state_i += 1
            self.arrays.add(e1)
            if len(args) >= 2:
                return f"numba_dema_inc({_arr(args[0])}, int({args[1]}), __bar_idx, {st}, {e1})"
            if not _is_series_arr(args[0]):
                return f"numba_dema_inc(close_arr, int({args[0]}), __bar_idx, {st}, {e1})"
            return f"numba_dema_inc({_arr(args[0])}, 9, __bar_idx, {st}, {e1})"
        if func_name == "ta_tema":
            # ta.tema(source, length) — triple nested EMA + two intermediate series
            if not args:
                return "np.nan"
            st = self._alloc_fixed_state("tema", 4)
            sid = self._ta_state_i
            self._ta_state_i += 1
            e1 = f"__tema_e1{sid}_arr"
            e2 = f"__tema_e2{sid}_arr"
            self.arrays.add(e1)
            self.arrays.add(e2)
            if len(args) >= 2:
                return f"numba_tema_inc({_arr(args[0])}, int({args[1]}), __bar_idx, {st}, {e1}, {e2})"
            if not _is_series_arr(args[0]):
                return f"numba_tema_inc(close_arr, int({args[0]}), __bar_idx, {st}, {e1}, {e2})"
            return f"numba_tema_inc({_arr(args[0])}, 9, __bar_idx, {st}, {e1}, {e2})"
        if func_name == "ta_swma":
            # ta.swma(source) — fixed 4-period symmetric weights (O(1) full formula)
            if not args:
                return "np.nan"
            if _is_series_arr(args[0]) or args[0].endswith("_arr") or "[" in args[0]:
                return f"numba_swma({_arr(args[0])}, __bar_idx)"
            return "numba_swma(close_arr, __bar_idx)"
        if func_name == "ta_tsi":
            # ta.tsi(source, short, long) or ta.tsi(short, long) on close
            st = self._alloc_fixed_state("tsi", 6)
            if len(args) >= 3 and _is_series_arr(args[0]):
                return f"numba_tsi_inc({_arr(args[0])}, int({args[1]}), int({args[2]}), __bar_idx, {st})"
            if len(args) >= 2:
                return f"numba_tsi_inc(close_arr, int({args[0]}), int({args[1]}), __bar_idx, {st})"
            return "np.nan"
        if func_name == "ta_valuewhen":
            # Prefer real history scan when cond is a series array; else current source
            if len(args) >= 2 and _is_series_arr(args[0]):
                occ = args[2] if len(args) > 2 else "0"
                occ_c = self._try_nonneg_int_const(occ)
                if occ_c is not None:
                    # Packed ring: [n_found, head, last_i, hist_0..hist_occ]
                    st = self._alloc_fixed_state("vw", 3 + occ_c + 1)
                    return f"numba_valuewhen_inc({_arr(args[0])}, {_arr(args[1])}, int({occ}), __bar_idx, {st})"
                return f"numba_valuewhen({_arr(args[0])}, {_arr(args[1])}, int({occ}), __bar_idx)"
            return args[1] if len(args) > 1 else "np.nan"
        if func_name in ("ta_pivothigh", "ta_pivotlow"):
            # ta.pivothigh(left, right) → high; ta.pivothigh(src, left, right)
            nb = "numba_pivothigh" if func_name == "ta_pivothigh" else "numba_pivotlow"
            default_src = "high_arr" if func_name == "ta_pivothigh" else "low_arr"
            if len(args) >= 3:
                src, left, right = args[0], args[1], args[2]
                return f"{nb}({_arr(src)}, pine_int({left}), pine_int({right}), __bar_idx)"
            if len(args) >= 2:
                left, right = args[0], args[1]
                return f"{nb}({default_src}, pine_int({left}), pine_int({right}), __bar_idx)"
            return f"{nb}({default_src}, 5, 5, __bar_idx)"
        if func_name == "ta_stoch":
            # ta.stoch(source, high, low, length) or ta.stoch(length)
            st = self._alloc_fixed_state("stoch", 5)
            if len(args) >= 4:
                return (
                    f"numba_stoch_inc({_arr(args[0])}, {_arr(args[1])}, {_arr(args[2])}, "
                    f"int({args[3]}), __bar_idx, {st})"
                )
            length = args[0] if args else "14"
            return f"numba_stoch_inc(close_arr, high_arr, low_arr, {self._emit_period(length)}, __bar_idx, {st})"
        if func_name == "ta_cci":
            # ta.cci(source, length) or ta.cci(length) → hlc3 approx as close
            st = self._alloc_fixed_state("cci", 2)
            if len(args) >= 2:
                return f"numba_cci_inc({_arr(args[0])}, int({args[1]}), __bar_idx, {st})"
            length = args[0] if args else "20"
            # typical price via (h+l+c)/3 not available as array — use close MVP
            return f"numba_cci_inc(close_arr, {self._emit_period(length)}, __bar_idx, {st})"
        if func_name == "ta_vwap":
            # ta.vwap([source[, anchor[, stdev_mult]]]) — cumulative source*vol / cum vol.
            # Default source is hlc3 (not close). Optional anchor bool resets
            # the cumulative window when true (reference ``ta.vwap(src, anchor)``).
            # 3-arg form returns (vwap, upper, lower) with volume-weighted stdev bands.
            if args:
                src = _arr(args[0])
            else:
                src = _arr("((high_arr[__bar_idx] + low_arr[__bar_idx] + close_arr[__bar_idx]) / 3.0)")
            if len(args) >= 3:
                st = self._alloc_fixed_state("vwap", 4)
                anc = _arr(f"(1.0 if ({args[1]}) else 0.0)")
                return f"numba_vwap_bands_inc({src}, vol_arr, {anc}, float({args[2]}), __bar_idx, {st})"
            st = self._alloc_fixed_state("vwap", 3)
            if len(args) >= 2:
                # Materialize anchor as 1.0/0.0 series for incremental reset.
                anc = _arr(f"(1.0 if ({args[1]}) else 0.0)")
                return f"numba_vwap_anchor_inc({src}, vol_arr, {anc}, __bar_idx, {st})"
            # Default anchor is the daily session (reference Pine): reset the
            # cumulative window on each new UTC day of ``time_arr``.
            anc = _arr(
                "(1.0 if __bar_idx > 0 and (time_arr[__bar_idx] // 86400000) != (time_arr[__bar_idx - 1] // 86400000) else 0.0)"
            )
            return f"numba_vwap_anchor_inc({src}, vol_arr, {anc}, __bar_idx, {st})"
        if func_name == "ta_max":
            # ta.max(source) → all-time high of series; ta.max(source, length) → highest
            if not args:
                return "np.nan"
            if len(args) >= 2:
                period = kwargs.get("length", args[1])
                st = self._alloc_fixed_state("hh", 3)
                return f"numba_highest_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
            # Running max from bar 0..i — O(1) incremental (was O(i) full scan)
            st = self._alloc_fixed_state("rmax", 2)
            return f"numba_running_max_inc({_arr(args[0])}, __bar_idx, {st})"
        if func_name == "ta_min":
            # ta.min(source) → all-time low; ta.min(source, length) → lowest
            if not args:
                return "np.nan"
            if len(args) >= 2:
                period = kwargs.get("length", args[1])
                st = self._alloc_fixed_state("ll", 3)
                return f"numba_lowest_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
            st = self._alloc_fixed_state("rmin", 2)
            return f"numba_running_min_inc({_arr(args[0])}, __bar_idx, {st})"
        if func_name == "ta_sar":
            # ta.sar(start, inc, max) using chart high/low
            start = args[0] if args else "0.02"
            inc = args[1] if len(args) > 1 else "0.02"
            maximum = args[2] if len(args) > 2 else "0.2"
            st = self._alloc_fixed_state("sar", 10)
            if len(args) >= 5 and _is_series_arr(args[0]):
                return (
                    f"numba_sar_inc({_arr(args[0])}, {_arr(args[1])}, float({args[2]}), "
                    f"float({args[3]}), float({args[4]}), __bar_idx, {st})"
                )
            return f"numba_sar_inc(high_arr, low_arr, float({start}), float({inc}), float({maximum}), __bar_idx, {st})"
        if func_name == "ta_percentile_nearest_rank":
            # ta.percentile_nearest_rank(source, length, percentage)
            if len(args) >= 3:
                return f"numba_percentile_nearest_rank({_arr(args[0])}, int({args[1]}), float({args[2]}), __bar_idx)"
            src = args[0] if args else "close_arr[__bar_idx]"
            length = args[1] if len(args) > 1 else "14"
            return f"numba_percentile_nearest_rank({_arr(src)}, {self._emit_period(length)}, 50.0, __bar_idx)"

        if func_name == "ta_barssince":
            # Prefer history scan when condition is a series array; else weak current stub
            if args and _is_series_arr(args[0]):
                st = self._alloc_fixed_state("barsince", 2)
                return f"numba_barssince_inc({_arr(args[0])}, __bar_idx, {st})"
            if args:
                return f"(0.0 if ({args[0]}) else np.nan)"
            return "np.nan"
        if func_name == "ta_linreg":
            # ta.linreg(source, length, offset=0)
            src = args[0] if args else "close_arr[__bar_idx]"
            length = args[1] if len(args) > 1 else "14"
            offset = args[2] if len(args) > 2 else "0"
            st = self._alloc_fixed_state("linreg", 3)
            return f"numba_linreg_inc({_arr(src)}, {self._emit_period(length)}, int({offset}), __bar_idx, {st})"
        if func_name == "ta_rci":
            # ta.rci(source, length) — Spearman rank correlation (no fixed state)
            if len(args) >= 2 and _is_series_arr(args[0]):
                return f"numba_rci({_arr(args[0])}, {self._emit_period(args[1])}, __bar_idx)"
            if len(args) >= 2:
                return f"numba_rci({_arr(args[0])}, {self._emit_period(args[1])}, __bar_idx)"
            length = args[0] if args else "10"
            return f"numba_rci(close_arr, {self._emit_period(length)}, __bar_idx)"
        if func_name == "ta_vwma":
            # ta.vwma(source, length) or ta.vwma(length) on close
            st = self._alloc_fixed_state("vwma", 3)
            if len(args) >= 2 and _is_series_arr(args[0]):
                return f"numba_vwma_inc({_arr(args[0])}, vol_arr, int({args[1]}), __bar_idx, {st})"
            length = args[0] if args else "14"
            return f"numba_vwma_inc(close_arr, vol_arr, {self._emit_period(length)}, __bar_idx, {st})"
        if func_name == "ta_mfi":
            # ta.mfi(length) | ta.mfi(source, length) | ta.mfi(h, l, c, v, length)
            # ``hlc3`` is an expression, not a series array. Treating it as the
            # length dropped the real period and scored MFI on a daily stub.
            st = self._alloc_fixed_state("mfi", 3)
            if len(args) >= 5:
                return (
                    f"numba_mfi_inc({_arr(args[0])}, {_arr(args[1])}, {_arr(args[2])}, "
                    f"{_arr(args[3])}, {self._emit_period(args[4])}, __bar_idx, {st})"
                )
            if len(args) >= 2:
                src = _arr(args[0])
                return f"numba_mfi_inc({src}, {src}, {src}, vol_arr, {self._emit_period(args[1])}, __bar_idx, {st})"
            length = args[0] if args else "14"
            return f"numba_mfi_inc(high_arr, low_arr, close_arr, vol_arr, {self._emit_period(length)}, __bar_idx, {st})"
        if func_name == "ta_rising":
            st = self._alloc_fixed_state("rise", 2)
            if len(args) >= 2:
                return f"numba_rising_inc({_arr(args[0])}, int({args[1]}), __bar_idx, {st})"
            if args and not _is_series_arr(args[0]):
                return f"numba_rising_inc(close_arr, int({args[0]}), __bar_idx, {st})"
            if args:
                return f"numba_rising_inc({_arr(args[0])}, 1, __bar_idx, {st})"
            return f"numba_rising_inc(close_arr, 1, __bar_idx, {st})"
        if func_name == "ta_falling":
            st = self._alloc_fixed_state("fall", 2)
            if len(args) >= 2:
                return f"numba_falling_inc({_arr(args[0])}, int({args[1]}), __bar_idx, {st})"
            if args and not _is_series_arr(args[0]):
                return f"numba_falling_inc(close_arr, int({args[0]}), __bar_idx, {st})"
            if args:
                return f"numba_falling_inc({_arr(args[0])}, 1, __bar_idx, {st})"
            return f"numba_falling_inc(close_arr, 1, __bar_idx, {st})"
        if func_name == "ta_highestbars":
            # ta.highestbars(source, length) or ta.highestbars(length) → high source
            st = self._alloc_fixed_state("hbars", 3)
            if len(args) >= 2:
                period = kwargs.get("length", args[1])
                return f"numba_highestbars_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
            if len(args) == 1:
                # One-arg form is always length (even if the expr is a series scalar like amp_arr[i])
                return f"numba_highestbars_inc(high_arr, int({args[0]}), __bar_idx, {st})"
            period = kwargs.get("length", "14")
            return f"numba_highestbars_inc(high_arr, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "ta_lowestbars":
            # ta.lowestbars(source, length) or ta.lowestbars(length) → low source
            st = self._alloc_fixed_state("lbars", 3)
            if len(args) >= 2:
                period = kwargs.get("length", args[1])
                return f"numba_lowestbars_inc({_arr(args[0])}, {self._emit_period(period)}, __bar_idx, {st})"
            if len(args) == 1:
                return f"numba_lowestbars_inc(low_arr, int({args[0]}), __bar_idx, {st})"
            period = kwargs.get("length", "14")
            return f"numba_lowestbars_inc(low_arr, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "ta_percentrank":
            # ta.percentrank(source, length)
            if len(args) >= 2:
                return f"numba_percentrank({_arr(args[0])}, int({args[1]}), __bar_idx)"
            if args:
                return f"numba_percentrank(close_arr, int({args[0]}), __bar_idx)"
            return "np.nan"
        if func_name == "ta_obv":
            # ta.obv / ta.obv() / ta.obv(close, volume)
            st = self._alloc_fixed_state("obv", 2)
            if len(args) >= 2 and _is_series_arr(args[0]):
                return f"numba_obv_inc({_arr(args[0])}, {_arr(args[1])}, __bar_idx, {st})"
            return f"numba_obv_inc(close_arr, vol_arr, __bar_idx, {st})"
        if func_name == "ta_wad":
            # 0-arg or (h,l,c,v) — use chart arrays when missing
            if len(args) >= 4:
                return f"numba_wad({_arr(args[0])}, {_arr(args[1])}, {_arr(args[2])}, {_arr(args[3])}, __bar_idx)"
            return "numba_wad(high_arr, low_arr, close_arr, vol_arr, __bar_idx)"
        if func_name == "ta_iii":
            if len(args) >= 3:
                return f"numba_iii({_arr(args[0])}, {_arr(args[1])}, {_arr(args[2])}, __bar_idx)"
            return "numba_iii(high_arr, low_arr, close_arr, __bar_idx)"
        if func_name == "ta_wvad":
            if len(args) >= 5:
                return (
                    f"numba_wvad({_arr(args[0])}, {_arr(args[1])}, {_arr(args[2])}, "
                    f"{_arr(args[3])}, {self._emit_period(args[4])}, __bar_idx)"
                )
            period = args[-1] if args else "20"
            return f"numba_wvad(high_arr, low_arr, close_arr, vol_arr, {self._emit_period(period)}, __bar_idx)"
        if func_name == "ta_nvi":
            st = self._alloc_fixed_state("nvi", 4)
            if len(args) >= 2 and _is_series_arr(args[0]):
                return f"numba_nvi_inc({_arr(args[0])}, {_arr(args[1])}, __bar_idx, {st})"
            return f"numba_nvi_inc(close_arr, vol_arr, __bar_idx, {st})"
        if func_name == "ta_pvi":
            st = self._alloc_fixed_state("pvi", 4)
            if len(args) >= 2 and _is_series_arr(args[0]):
                return f"numba_pvi_inc({_arr(args[0])}, {_arr(args[1])}, __bar_idx, {st})"
            return f"numba_pvi_inc(close_arr, vol_arr, __bar_idx, {st})"
        if func_name == "ta_roc":
            # ta.roc(source, length)
            if len(args) >= 2:
                return f"numba_roc({_arr(args[0])}, int({args[1]}), __bar_idx)"
            if args and not _is_series_arr(args[0]):
                return f"numba_roc(close_arr, int({args[0]}), __bar_idx)"
            if args:
                return f"numba_roc({_arr(args[0])}, 1, __bar_idx)"
            return "np.nan"
        if func_name == "ta_kama":
            # ta.kama(source, length[, fast=2, slow=30])
            if not args:
                return "np.nan"
            src = args[0]
            if len(args) == 1 and not _is_series_arr(args[0]):
                src = "close_arr[__bar_idx]"
                length = args[0]
                fast, slow = "2", "30"
            else:
                length = args[1] if len(args) > 1 else "10"
                fast = kwargs.get("fastLength", args[2] if len(args) > 2 else "2")
                slow = kwargs.get("slowLength", args[3] if len(args) > 3 else "30")
            st = self._alloc_fixed_state("kama", 3)
            return (
                f"numba_kama_inc({_arr(src)}, {self._emit_period(length)}, int({fast}), int({slow}), __bar_idx, {st})"
            )
        if func_name == "ta_cmf":
            # ta.cmf(period) | ta.cmf(close, high, low, volume, period)
            st = self._alloc_fixed_state("cmf", 3)
            if len(args) >= 5 and _is_series_arr(args[0]):
                return (
                    f"numba_cmf_inc({_arr(args[1])}, {_arr(args[2])}, {_arr(args[0])}, "
                    f"{_arr(args[3])}, {self._emit_period(args[4])}, __bar_idx, {st})"
                )
            period = args[0] if args else "20"
            return f"numba_cmf_inc(high_arr, low_arr, close_arr, vol_arr, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "ta_stochrsi":
            # ta.stochrsi(rsiLength, stochLength) on close → (stochrsi, signal)
            if len(args) >= 3 and _is_series_arr(args[0]):
                src = _arr(args[0])
                rsi_len = args[1]
                stoch_len = args[2]
            elif len(args) >= 2:
                src = "close_arr"
                rsi_len = kwargs.get("rsi_length", args[0])
                stoch_len = kwargs.get("stoch_length", args[1])
            elif len(args) == 1:
                src = "close_arr"
                rsi_len = args[0]
                stoch_len = args[0]
            else:
                src = "close_arr"
                rsi_len, stoch_len = "14", "14"
            stoch_c = self._try_nonneg_int_const(str(stoch_len).strip())
            if stoch_c is not None and stoch_c > 0:
                st = self._alloc_fixed_state("srsi", 3 + stoch_c)
                return (
                    f"numba_stochrsi_inc({src if src.endswith('_arr') else _arr(src)}, "
                    f"{self._emit_period(rsi_len)}, {stoch_c}, __bar_idx, {st})"
                )
            return (
                f"numba_stochrsi({src if src.endswith('_arr') else _arr(src)}, "
                f"{self._emit_period(rsi_len)}, {self._emit_period(stoch_len)}, "
                f"__bar_idx)"
            )
        if func_name in ("ta_accdist", "ta_ad"):
            st = self._alloc_fixed_state("ad", 2)
            if len(args) >= 4 and _is_series_arr(args[0]):
                return (
                    f"numba_accdist_inc({_arr(args[0])}, {_arr(args[1])}, "
                    f"{_arr(args[2])}, {_arr(args[3])}, __bar_idx, {st})"
                )
            return f"numba_accdist_inc(high_arr, low_arr, close_arr, vol_arr, __bar_idx, {st})"
        if func_name in ("ta_pvt", "ta_vpt"):
            st = self._alloc_fixed_state("pvt", 2)
            if len(args) >= 2 and _is_series_arr(args[0]):
                return f"numba_pvt_inc({_arr(args[0])}, {_arr(args[1])}, __bar_idx, {st})"
            return f"numba_pvt_inc(close_arr, vol_arr, __bar_idx, {st})"
        if func_name == "ta_ao":
            # ta.ao / ta.ao() / ta.ao(fast, slow) — SMA(hl2,fast) - SMA(hl2,slow)
            fast = args[0] if args else "5"
            slow = args[1] if len(args) > 1 else "34"
            return f"numba_ao(high_arr, low_arr, {self._emit_period(fast)}, {self._emit_period(slow)}, __bar_idx)"
        if func_name == "ta_aroon":
            # ta.aroon(length) → (aroonDown, aroonUp)
            # TradingView/ta.aroon (import-lib method) → (Aroon-Up, Aroon-Down)
            length = kwargs.get("length", args[0] if args else "14")
            period = self._emit_period(length)
            if import_lib_method:
                return f"numba_aroon_up_down(high_arr, low_arr, {period}, __bar_idx)"
            return f"numba_aroon(high_arr, low_arr, {period}, __bar_idx)"
        if func_name in ("nz",):
            if not args:
                return "0.0"
            repl = args[1] if len(args) > 1 else "0.0"
            # String/object series: avoid numba_nz (isnan on unicode fails)
            arg_node = arg_nodes[0] if arg_nodes else None
            repl_node = arg_nodes[1] if len(arg_nodes) > 1 else None
            if (
                self.object_mode
                or self._looks_like_string_expr(args[0])
                or self._looks_like_string_expr(repl)
                or args[0] in self.string_series
                or args[0] in self.string_scalars
                or repl in self.string_series
                or repl in self.string_scalars
                or not self._is_numeric_nz_arg(arg_node, args[0])
                or not self._is_numeric_nz_arg(repl_node, repl)
            ):
                self.object_mode = True
                return f"nz_py({args[0]}, {repl})"
            return f"numba_nz({args[0]}, {repl})"
        if func_name == "fixnan":
            # Reference Pine carries the last non-na sample forward (leading
            # na stays na). Materialize the argument as a series and scan back.
            # Color/string series must not reach an njit float kernel.
            if not args:
                return "np.nan"
            arg = args[0]
            if self._looks_like_string_expr(arg) or arg in self.string_series or arg in self.string_scalars:
                self.object_mode = True
                return f"nz_py({arg}, None)"
            src = self._materialize_series_source(arg)
            return f"numba_fixnan({src}, __bar_idx)"
        if func_name in ("complex_new", "complex_arr_new"):
            # complex.new(real, imag) → object dict handle
            self.object_mode = True
            real = args[0] if args else "0.0"
            imag = args[1] if len(args) > 1 else "0.0"
            return f"{{'real': float({real}), 'imag': float({imag})}}"
        if func_name in ("math_abs", "abs"):
            return f"numba_abs({args[0]})" if args else "np.nan"
        if func_name in ("math_max", "max"):
            if not args:
                return "np.nan"
            if len(args) == 1:
                return args[0]
            # math.max takes 2+ values — nest pairwise numba_max
            expr = args[0]
            for a in args[1:]:
                expr = f"numba_max({expr}, {a})"
            return expr
        if func_name in ("math_min", "min"):
            if not args:
                return "np.nan"
            if len(args) == 1:
                return args[0]
            expr = args[0]
            for a in args[1:]:
                expr = f"numba_min({expr}, {a})"
            return expr
        if func_name in ("math_isfinite", "isfinite"):
            return f"np.isfinite({args[0]})" if args else "False"
        if func_name in ("math_isnan", "isnan"):
            return f"np.isnan({args[0]})" if args else "True"
        if func_name in ("math_sqrt", "sqrt"):
            return f"np.sqrt({args[0]})" if args else "np.nan"
        if func_name == "avg":
            if not args:
                return "np.nan"
            return "(" + "+".join(args) + f") / {len(args)}"
        if func_name in ("math_exp", "exp"):
            return f"np.exp({args[0]})" if args else "np.nan"
        if func_name in ("math_log", "log"):
            if not args:
                return "np.nan"
            base = args[1] if len(args) > 1 else kwargs.get("base")
            # One-arg stays np.log (natural). The base form is na for base 1.
            if base is None:
                return f"np.log({args[0]})"
            return f"numba_log({args[0]}, {base})"
        if func_name in ("math_log10", "log10"):
            return f"np.log10({args[0]})" if args else "np.nan"
        if func_name in ("math_pow", "pow"):
            if not args:
                return "np.nan"
            # na ** 0 is 1 in IEEE. numba_pow keeps na.
            if len(args) > 1:
                return f"numba_pow({args[0]}, {args[1]})"
            return f"({args[0]} ** 2)"
        if func_name in ("math_round", "round"):
            # User ``round(value)`` UDF (def ``round_``) must keep extras arity.
            if func_name == "round" and ("round" in self.user_funcs or "round_" in self.user_funcs):
                return self._emit_user_func_call("round", args, kwargs)
            value = args[0] if args else None
            prec = args[1] if len(args) > 1 else kwargs.get("precision")
            if value is None:
                return "0.0"
            # Precision was dropped before (compile rounded to an integer).
            call = f"numba_round({value}, 0.0)" if prec is None else f"numba_round({value}, {prec})"
            unsafe = not self._is_safe_numeric_expr(value) or (
                prec is not None and not self._is_safe_numeric_expr(prec)
            )
            if self.object_mode or unsafe:
                self.object_mode = True
            return call
        if func_name in ("math_floor", "floor"):
            return f"float(np.floor({args[0]}))" if args else "0.0"
        if func_name in ("math_ceil", "ceil"):
            return f"float(np.ceil({args[0]}))" if args else "0.0"
        if func_name in ("math_sign", "sign"):
            return f"float(np.sign({args[0]}))" if args else "0.0"
        if func_name == "math_round_to_mintick":
            # Without symbol mintick series, round to integer ticks stub
            if not args:
                return "0.0"
            if self.object_mode or not self._is_safe_numeric_expr(args[0]):
                self.object_mode = True
                return f"safe_float(np.round(safe_float({args[0]})))"
            return f"float(np.round({args[0]}))"
        if func_name == "math_sum":
            period = args[1] if len(args) > 1 else "14"
            src_e = args[0] if args else "close_arr[__bar_idx]"
            st = self._alloc_fixed_state("msum", 2)
            return f"numba_sum_inc({_arr(src_e)}, {self._emit_period(period)}, __bar_idx, {st})"
        if func_name == "math_avg":
            # reference ``math.avg(number0, number1, ...)`` — arithmetic mean of the
            # arguments (not a rolling window; use ta.sma / math.sum for that).
            # Prior emit treated the 2-arg form as SMA(source, length), which
            # crashed on ``math.avg(get, array.get(levels, j+1))`` by feeding
            # object-dtype series into numba_sma_inc.
            if not args:
                return "np.nan"
            if len(args) == 1:
                a0 = args[0]
                if self.object_mode or not self._is_safe_numeric_expr(a0):
                    self.object_mode = True
                    return f"safe_float({a0})"
                return f"({a0})"
            needs_safe = self.object_mode or any(not self._is_safe_numeric_expr(a) for a in args)
            if needs_safe:
                self.object_mode = True
                joined = " + ".join(f"safe_float({a})" for a in args)
                return f"(({joined}) / {len(args)})"
            # Emit via np.add/np.divide so the whole expr is ``_is_safe_numeric``
            # (startswith ``np.``) and stays on the nopython path. A raw
            # ``(a+b)/n`` form contains ``[`` from series loads and would force
            # object mode at plot/store sites.
            acc = args[0]
            for a in args[1:]:
                acc = f"np.add({acc}, {a})"
            return f"np.divide({acc}, {float(len(args))})"
        if func_name == "math_random":
            # Deterministic stub (midpoint). Pure float — stay numeric/nopython.
            return "0.5"
        if func_name == "color_rgb":
            self.object_mode = True
            return repr("#000000")
        if func_name in ("color_r", "color_g", "color_b", "color_t"):
            return "0.0"
        if func_name in ("math_cos", "cos"):
            return f"np.cos({args[0]})" if args else "np.nan"
        if func_name in ("math_sin", "sin"):
            return f"np.sin({args[0]})" if args else "np.nan"
        if func_name in ("math_tan", "tan"):
            return f"np.tan({args[0]})" if args else "np.nan"
        if func_name in ("math_tanh", "tanh"):
            # Mirror cos/sin: bare np.* so pure-numeric scripts stay nopython
            # (safe_float is pure Python and thrashing object_mode via plot).
            return f"np.tanh({args[0]})" if args else "np.nan"
        if func_name in ("math_sinh", "sinh"):
            return f"np.sinh({args[0]})" if args else "np.nan"
        if func_name in ("math_cosh", "cosh"):
            return f"np.cosh({args[0]})" if args else "np.nan"
        if func_name in ("math_asin", "asin"):
            return f"np.arcsin({args[0]})" if args else "np.nan"
        if func_name in ("math_acos", "acos"):
            return f"np.arccos({args[0]})" if args else "np.nan"
        if func_name in ("math_atan", "atan"):
            return f"np.arctan({args[0]})" if args else "np.nan"
        if func_name == "math_atan2":
            if len(args) >= 2:
                return f"np.arctan2({args[0]}, {args[1]})"
            return "np.nan"
        if func_name == "na":
            # Pine na(x) → bool; bare `na` constant is visit_Name → np.nan
            if args:
                # NaN-safe: x != x is True for float NaN; also treat None as na
                return f"(({args[0]}) is None or ({args[0]}) != ({args[0]}))"
            return "True"
        if func_name == "iff":
            # v3 iff(cond, then, else). ``na`` yields na (not the then-branch).
            # Both branches are evaluated, matching the interpreter: ``iff`` is
            # a call there, so the arguments run before the builtin. A lazy
            # ternary does not type-check in nopython when the condition is a
            # bool (``close > open``).
            if len(args) >= 3:
                return f"pine_iff({args[0]}, {args[1]}, {args[2]})"
            return "np.nan"
        if func_name == "heikinashi":
            # Bare heikinashi(symbol) — same as ticker.heikinashi (chart HA)
            self._ensure_heikinashi_arrays()
            return repr("__HEIKINASHI__")
        if func_name == "float":
            if not args:
                return "np.nan"
            arg = args[0]
            # Known-numeric path: identity (float of float series / literals).
            # ``safe_float`` is Python — do not emit it under nopython.
            if self._is_safe_numeric_expr(arg) and not self.object_mode:
                return arg
            # Object / UDT / None / hline handle / function / string → na-safe
            self.object_mode = True
            return f"safe_float({arg})"
        if func_name == "int":
            if not args:
                return "0"
            arg = args[0]
            # Always pine_int: Python ``int(nan)`` raises; Pine ``int(na)`` is na.
            # Truncates finite floats toward zero. nopython via njit overload.
            return f"pine_int({arg})"
        if func_name == "bool":
            if not args:
                return "False"
            arg = args[0]
            # Python ``bool(nan)`` is True; Pine ``bool(na)`` is false.
            return f"pine_bool({arg})"
        if func_name == "string":
            self.object_mode = True
            return f"pine_string({args[0]})" if args else "''"

        # math.todegrees / math.toradians (and bare aliases)
        if func_name in ("math_todegrees", "todegrees"):
            a0 = args[0] if args else "0.0"
            if self.object_mode or not self._is_safe_numeric_expr(a0):
                self.object_mode = True
                return f"(safe_float({a0}) * 180.0 / 3.141592653589793)"
            return f"(({a0}) * 180.0 / 3.141592653589793)"
        if func_name in ("math_toradians", "toradians"):
            a0 = args[0] if args else "0.0"
            if self.object_mode or not self._is_safe_numeric_expr(a0):
                self.object_mode = True
                return f"(safe_float({a0}) * 3.141592653589793 / 180.0)"
            return f"(({a0}) * 3.141592653589793 / 180.0)"

        # Common external-library method stubs (import alias.method → bare name)
        if func_name in ("init", "console_init") or func_name.endswith("_init"):
            self.object_mode = True
            # DebugConsole.init → [table, array] multi-unpack expects a 2-tuple
            return "(None, None)"
        if func_name in (
            "rgb_to_hsl",
            "hsl_to_rgb",
            "perceptron",
            "layer",
            "function",
            "activation",
        ):
            self.object_mode = True
            return "np.nan" if import_lib_method else "None"
        if func_name in ("array_range",) or (func_name.endswith("_range") and "array" in func_name):
            self.object_mode = True
            # array.range(start, end) or range(n) → list
            if len(args) >= 2:
                return f"list(range(int(safe_float({args[0]})), int(safe_float({args[1]}))))"
            if args:
                return f"list(range(int(safe_float({args[0]}))))"
            return "[]"

        # Unknown call: object mode + no-op stub to avoid NameError
        # (external library methods not present in corpus isolation).
        self.object_mode = True
        if import_lib_method:
            # Library sources are resolved before UDF dispatch; only the legacy
            # no-source stub reaches this fallback.
            return "np.nan"
        # Missing non-library call is Pine na — never Python None
        # (``float(None)`` in ta.cross / plot / series stores).
        # Multi-unpack destinations need a sequence; single assign gets None.
        return "None"

    def _is_unknown_library_call(self, node) -> bool:
        """True for ``alias.member(...)`` with no inlined library method.

        Interpret resolves such a call to a chainable ``_StubLib`` (any member
        access or call returns the stub itself); the compiler lowers it to
        ``np.nan``. Used to mark stub-holding names and UDT fields.
        """
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in self.import_aliases
            and (node.func.value.id, node.func.attr) not in self.library_methods
        )

    def _is_library_stub_receiver(self, expr) -> bool:
        """True when *expr* is rooted at an import-stub object.

        Interpret's ``_StubLib`` returns itself from every member access and
        call, so ``x``, ``x.field``, ``x.a.b``, ``x.method().field``, and a UDT
        field whose default is an unknown library call (``b.s.pivots``) are all
        stubs. ``size``/``length``/``len`` on any of them is 0, not na.
        """
        node = expr
        while True:
            if isinstance(node, ast.Name):
                return node.id in self.library_stub_vars
            if isinstance(node, ast.Attribute):
                if self._is_udt_stub_field(node):
                    return True
                node = node.value
                continue
            if isinstance(node, ast.Call):
                node = node.func
                continue
            return False

    def _is_udt_stub_field(self, node: ast.Attribute) -> bool:
        """True when ``base.field`` is a UDT field seeded from an unknown library call."""
        base = node.value
        if not isinstance(base, ast.Name):
            return False
        type_id = self.udt_var_types.get(base.id)
        if not type_id:
            return False
        return node.attr in self.udt_stub_fields.get(type_id, ())

    def _array_size_arg_is_stub(self, node: ast.Call) -> bool:
        """True when ``array.size(<arg>)`` receives an import-stub receiver.

        The stub's ``size``/``length``/``len`` (method form) are 0 in interpret;
        the namespace form must not lower the stub to ``na`` and diverge.
        """
        for arg in node.args:
            name = getattr(arg, "name", None)
            if name not in (None, "id"):
                continue
            value = getattr(arg, "value", arg)
            if self._is_library_stub_receiver(value):
                return True
        return False

    def _call_prefers_array_method(self, func: ast.Attribute) -> bool:
        """True when ``recv.verb()`` is a collection builtin, not a user method."""
        recv = func.value
        if isinstance(recv, ast.Name):
            ty = self.udt_var_types.get(recv.id) or ""
            return ty == "array" or ty.startswith("array<") or ty.startswith("array ")
        if _is_chart_point_namespace(recv):
            # ``chart.point.copy(pt)`` / ``chart.point.from_index(...)``. The
            # receiver is a *namespace*, not a collection: claiming it here
            # lowered ``copy`` to ``array_copy`` before the chart.point branch
            # could run, emitting ``array_copy_value(None)`` and NaN prices.
            return False
        return isinstance(recv, (ast.Attribute, ast.Call))

    def _drawing_builtin_ns(self, func: ast.Attribute) -> str | None:
        """Namespace when ``recv.method()`` is a drawing builtin, not a user method.

        The receiver name is typed while compiling ``method m(label id, …)``
        (``udt_var_types``). Untyped chart variables still use the user method,
        whose body then calls this builtin.
        """
        recv = func.value
        if not isinstance(recv, ast.Name):
            return None
        ty = self.udt_var_types.get(recv.id)
        if not ty:
            return None
        return _DRAWING_TYPE_NS.get(ty)

    def _type_spec_name(self, spec) -> str | None:
        """Coarse Pine type id from a Param/Assign type spec (``series color`` → color)."""
        if spec is None:
            return None
        if isinstance(spec, ast.Qualify):
            return self._type_spec_name(spec.value)
        if isinstance(spec, ast.Specialize):
            return self._type_spec_name(spec.value)
        if type(spec).__name__ == "Subscript":
            return self._type_spec_name(getattr(spec, "value", None))
        if isinstance(spec, ast.Name):
            return spec.id
        if isinstance(spec, ast.Attribute):
            parts: list[str] = []
            cur = spec
            while isinstance(cur, ast.Attribute):
                parts.append(cur.attr)
                cur = cur.value
            if isinstance(cur, ast.Name):
                parts.append(cur.id)
            parts.reverse()
            if len(parts) == 2 and (parts[0], parts[1]) in self.library_types:
                # ``lib.Box`` in a declaration/param → registered UDT name.
                return self.library_types[(parts[0], parts[1])]
            return ".".join(parts) if parts else None
        return None

    def _library_type_name(self, type_expr) -> str | None:
        """Resolve ``Type`` / ``alias.Type`` to a registered UDT type name."""
        if isinstance(type_expr, ast.Name):
            return type_expr.id if type_expr.id in self.udt_types else None
        if isinstance(type_expr, ast.Attribute) and isinstance(type_expr.value, ast.Name):
            return self.library_types.get((type_expr.value.id, type_expr.attr))
        return None

    def _infer_udf_arg_type(self, node, expr: str | None = None) -> str | None:
        """Infer a coarse type tag for UDF overload dispatch (float/bool/color/…)."""
        if node is not None and hasattr(node, "value") and hasattr(node, "name"):
            node = node.value
        if node is not None:
            if isinstance(node, (ast.Compare, ast.BoolOp)):
                return "bool"
            if isinstance(node, ast.UnaryOp) and isinstance(getattr(node, "op", None), ast.Not):
                return "bool"
            if isinstance(node, ast.Constant):
                v = node.value
                if isinstance(v, bool):
                    return "bool"
                if isinstance(v, str):
                    s = v.strip()
                    if s.startswith("#") or s.startswith("rgb") or s.startswith("color."):
                        return "color"
                    return "string"
                if isinstance(v, int) and not isinstance(v, bool):
                    return "int"
                if isinstance(v, float):
                    return "float"
            if isinstance(node, ast.Name):
                if node.id in ("true", "false"):
                    return "bool"
                if node.id in self.udt_var_types:
                    return self.udt_var_types[node.id]
                if node.id in self.udt_vars:
                    return self.udt_var_types.get(node.id)
                if node.id in self.string_series or node.id in self.string_scalars:
                    return "string"
                if node.id in (
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "hl2",
                    "hlc3",
                    "ohlc4",
                    "hlcc4",
                ):
                    return "float"
                if f"{node.id}_arr" in self.arrays and node.id not in self.udt_vars:
                    return "float"
            if isinstance(node, ast.Attribute):
                if isinstance(node.value, ast.Name) and node.value.id == "color":
                    return "color"
                if isinstance(node.value, ast.Name) and node.value.id == "chart" and "color" in node.attr:
                    return "color"
                # ``this.wins.getAvgProfit()`` — field type of the receiver UDT.
                obj_t = self._infer_udf_arg_type(node.value)
                if obj_t:
                    ft = (self.udt_field_types.get(obj_t) or {}).get(node.attr)
                    if ft:
                        return ft
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Specialize):
                    f = f.value
                if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
                    if f.value.id == "color":
                        return "color"
                    if f.value.id == "str":
                        return "string"
            if isinstance(node, ast.BinOp):
                if isinstance(node.op, ast.Add) and (
                    self._is_stringy_value(node.left) or self._is_stringy_value(node.right)
                ):
                    return "string"
                return "float"
            if isinstance(node, ast.Conditional):
                a = self._infer_udf_arg_type(node.body)
                b = self._infer_udf_arg_type(node.orelse)
                if a and a == b:
                    return a
                if {a, b} <= {"int", "float"}:
                    return "float"
                if a in ("color", "string"):
                    return a
                if b in ("color", "string"):
                    return b
        if expr:
            return self._receiver_type_from_expr(expr)
        return None

    def _receiver_type_from_expr(self, expr: str) -> str | None:
        """Infer a coarse type tag from a visited Python argument expression."""
        if not expr:
            return None
        s = expr.strip()
        if self._is_quoted_string_expr(s):
            inner = s[1:-1].strip()
            if inner.startswith("#") or inner.startswith("rgb") or inner.startswith("color."):
                return "color"
            return "string"
        if re.search(r"""['\"]#""", s):
            return "color"
        if s in ("True", "False"):
            return "bool"
        if " if " not in s and re.search(r"(==|!=|<=|>=|<|>)", s):
            return "bool"
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s):
            if s in self.udt_var_types:
                return self.udt_var_types[s]
            if s in self.udt_vars:
                return self.udt_var_types.get(s)
            if s in self.string_scalars or s in self.string_series:
                return "string"
        ug = re.fullmatch(r"udt_get_field\((.+),\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\)", s)
        if ug:
            base_t = self._receiver_type_from_expr(ug.group(1).strip())
            if not base_t:
                base_t = self.udt_var_types.get(ug.group(1).strip())
            if base_t:
                ft = (self.udt_field_types.get(base_t) or {}).get(ug.group(2))
                if ft:
                    return ft
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)_arr\[__bar_idx\]", s)
        if m:
            base = m.group(1)
            if base.startswith("__user_"):
                base = base[len("__user_") :]
            if base in self.udt_var_types:
                return self.udt_var_types[base]
            if base in self.udt_vars:
                return self.udt_var_types.get(base)
            if base in self.string_series or base in self.string_scalars:
                return "string"
            return "float"
        call = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\(.*\)", s)
        if call:
            return_types = self.func_return_udt_types.get(call.group(1))
            if return_types and len(return_types) == 1:
                return next(iter(return_types))
        if s.endswith("[__bar_idx]") or self._is_safe_numeric_expr(s):
            return "float"
        return None

    def _udf_type_match_score(self, tag: str | None, inferred: str | None) -> int:
        """Higher is better; -1 means this overload cannot accept *inferred*."""
        if not tag:
            return 1
        tag_l = tag.lower()
        inf = (inferred or "").lower()
        if not inf:
            return 5
        if tag_l == "bool":
            return 90 if inf == "bool" else -1
        if tag_l == "int":
            if inf == "int":
                return 80
            if inf == "float":
                return 40
            return -1
        if tag_l == "float":
            if inf == "float":
                return 85
            if inf == "int":
                return 50
            return -1
        if tag_l == "color":
            if inf == "color":
                return 90
            if inf == "string":
                return 60
            return -1
        if tag_l == "string":
            if inf == "string":
                return 90
            if inf == "color":
                return 50
            return -1
        if inf == tag_l:
            return 80
        return -1

    def _resolve_user_func_overload(
        self,
        pine_name: str,
        provided: int,
        recv_type: str | None,
    ) -> str:
        """Pick an emitted UDF impl by arity, then same-arity argument type.

        Different-arity overloads (``update()`` vs ``update(x, …)``) stay on the
        formal-count map. Same-arity ``negate(float)`` / ``negate(bool)`` /
        ``negate(color)`` dispatch by the first argument's inferred type.
        """
        overloads = list(self.func_overloads.get(pine_name) or [])
        ov = f"{pine_name}__{provided}"
        typed_key = f"{pine_name}__{provided}__{recv_type}" if recv_type else None
        if typed_key and typed_key in self.func_name_map:
            return self.func_name_map[typed_key]

        def _formal_n(py: str) -> int:
            params = self.func_param_names.get(py)
            if params is not None:
                return len(params)
            return provided

        def _defaults_n(py: str) -> int:
            d = self.func_param_defaults.get(py) or {}
            return len(d)

        cands: list[str] = []
        for py in overloads:
            n = _formal_n(py)
            required = max(0, n - _defaults_n(py))
            if required <= provided <= n:
                cands.append(py)
        if not cands:
            if ov in self.func_name_map:
                return self.func_name_map[ov]
            return self.func_name_map.get(pine_name, pine_name)
        if len(cands) == 1:
            return cands[0]
        if recv_type:
            scored: list[tuple[int, int, str]] = []
            for i, py in enumerate(cands):
                tag = self.func_receiver_types.get(py)
                score = self._udf_type_match_score(tag, recv_type)
                if score >= 0:
                    scored.append((score, i, py))
            if scored:
                scored.sort(key=lambda t: (t[0], t[1]))
                return scored[-1][2]
        exact = [py for py in cands if _formal_n(py) == provided]
        if exact:
            return exact[-1]
        if ov in self.func_name_map:
            return self.func_name_map[ov]
        return cands[-1]

    def _emit_user_func_call(
        self,
        func_name: str,
        args: list[str],
        kwargs: dict[str, str] | None = None,
        *,
        arg_nodes: list | None = None,
    ) -> str:
        """Emit a call to a user-defined function with series/state plumbing.

        Maps keyword args by param name, fills missing params from declared
        defaults, and pads remaining gaps with ``np.nan``.
        """
        kwargs = kwargs or {}
        # Overload remap selects the emitted def (``round__1`` → ``round_``,
        # ``update`` + 2 user args + defaults → ``update__9``). Chart extras are
        # appended *after* this choice and must not count toward arity.
        pine_key = func_name
        provided = len(args) + len(kwargs)
        recv = None
        if arg_nodes:
            recv = self._infer_udf_arg_type(arg_nodes[0], args[0] if args else None)
        if not recv and args:
            recv = self._receiver_type_from_expr(args[0])
        func_name = self._resolve_user_func_overload(pine_key, provided, recv)
        if func_name in self.library_udt_methods and recv:
            declared = self.func_receiver_types.get(func_name)
            if declared and self._udf_type_match_score(declared, recv) < 0:
                # Instance form of a library UDT method on a non-UDT receiver
                # (``close.bump()``) must fail closed, not return na.
                self.library_inline_error = (
                    f"library method {pine_key} expects a {declared} receiver, got {recv}; use mode=interpret or auto"
                )
                return "np.nan"
        py_mapped = self.func_name_map.get(func_name, self.func_name_map.get(pine_key, func_name))
        # Do not fall back to the Pine id after a distinct overload remap —
        # later defs must not leak last-wins metadata onto the first py name.
        ov = f"{pine_key}__{provided}"
        meta_keys: tuple[str, ...] = (func_name, py_mapped)
        if func_name in (pine_key, self.func_name_map.get(pine_key)):
            meta_keys = (func_name, pine_key, py_mapped, ov)

        def _meta(mapping, default):
            for k in meta_keys:
                if k in mapping:
                    return mapping[k]
            return default

        param_names = _meta(self.func_param_names, [])
        if not param_names:
            param_names = self.func_param_names.get(ov, [])
        defaults = _meta(self.func_param_defaults, {})
        series_set = _meta(self.func_series_params, set())
        series_locals = _meta(self.func_series_locals, [])
        st_params = _meta(self.func_st_params, [])

        def _series_arg(pname: str | None, a: str) -> str:
            """Pass full series arrays for series params; materialize exprs."""
            if not pname or pname not in series_set:
                return a
            if a.endswith("[__bar_idx]"):
                return a[: -len("[__bar_idx]")]
            # Expression / scalar → materialize into synthetic series so
            # numba_* / history inside the UDF can index full arrays.
            return self._materialize_series_source(a)

        call_args: list[str] = []
        if param_names:
            for i, pname in enumerate(param_names):
                if i < len(args):
                    val = args[i]
                elif pname in kwargs:
                    val = kwargs[pname]
                elif pname in defaults:
                    val = defaults[pname]
                else:
                    val = "np.nan"
                call_args.append(_series_arg(pname, val))
            for i in range(len(param_names), len(args)):
                call_args.append(args[i])
        else:
            for a in args:
                call_args.append(a)
            for k in sorted(kwargs):
                if k not in param_names:
                    call_args.append(kwargs[k])

        # Param order must match visit_FunctionDef:
        #   formals, series_locals, st_refs, free_scalars, free_series,
        #   [__drawings], [n_bars], [chart...], [__strategy]
        #
        # Pine: each call of a UDF has independent series/TA state. Clone
        # ``__st_*`` series-locals and ``__*_st`` incremental buffers so multi
        # call-sites (MA ribbon, KST smaroc, PPO esma) do not share state.
        self._udf_call_site_i += 1
        for s in series_locals:
            call_args.append(self._clone_state_arg_for_call(f"__st_{func_name}_{s}"))
        for st in st_params:
            if self._is_series_local_state(st) or self._is_ta_state_buf(st):
                call_args.append(self._clone_state_arg_for_call(st))
            else:
                call_args.append(st)
        free_scalars = _meta(getattr(self, "func_free_scalars", {}), [])
        for sc in free_scalars:
            # Prefer current bar of a series array when the outer var is series-like
            arr = f"{sc}_arr"
            if arr in self.arrays or sc in self.string_series or sc in self.udt_vars:
                call_args.append(f"{arr}[__bar_idx]")
            elif sc in self.import_aliases:
                # Library namespace — Pine na (methods already lowered without alias)
                call_args.append("np.nan")
            elif sc in self.scalar_vars or sc in self.map_vars:
                call_args.append(self._py_ident(sc) if sc in self.ident_map else sc)
            # Outer series written every bar as *_arr, or scalar not yet known
            elif any(a == arr or a.startswith(sc) for a in self.arrays):
                call_args.append(f"{arr}[__bar_idx]")
            # May be input.color scalar assigned later — pass bare name
            # only when it is a known outer; else None to avoid NameError
            elif sc in self.scalar_vars or sc in self.map_vars or sc in self.arrays:
                call_args.append(sc)
            else:
                # Unknown free (import alias missed / undeclared) — Pine na
                call_args.append("np.nan")
        free_series = _meta(getattr(self, "func_free_series", {}), [])
        for fs in free_series:
            if self._is_ta_state_buf(fs) or self._is_series_local_state(fs):
                call_args.append(self._clone_state_arg_for_call(fs))
            else:
                call_args.append(fs)
        if _meta(getattr(self, "func_needs_drawings", {}), False):
            call_args.append("__drawings")
        if _meta(getattr(self, "func_needs_n_bars", {}), False):
            call_args.append("n_bars")
        # Chart context only when the def was emitted with it (func_needs_bar).
        # Lookup by py name (``round_``) as well as Pine ``round``.
        if _meta(self.func_needs_bar, False):
            for extra in (
                "open_arr",
                "high_arr",
                "low_arr",
                "close_arr",
                "vol_arr",
                "time_arr",
                "__bar_idx",
                *self._BARSTATE_CTX,
            ):
                call_args.append(extra)
        if _meta(getattr(self, "func_needs_data_feed", {}), False):
            call_args.append("data_feed")
            call_args.append("data_provider")
        if _meta(self.func_needs_strategy, False):
            call_args.append("__strategy")
        # Emit safe def name for keywords (``from`` → ``from_``) / builtins (``round_``)
        py_name = self.func_name_map.get(func_name, self.func_name_map.get(pine_key, func_name))
        return f"{py_name}({', '.join(call_args)})"

    def _emit_strategy_call(self, func_name: str, args: list[str], kwargs: dict[str, str]) -> str:
        """Emit CompileStrategyBroker method call; force object mode."""
        self.object_mode = True
        self.uses_strategy = True
        method = func_name[len("strategy_") :]  # entry, close, order, …
        # Currency conversion stubs (interpret is identity). Empty emit here
        # produced ``x =  if __bar_idx == 0 else …`` (invalid syntax).
        if method in ("convert_to_account", "convert_to_symbol"):
            if args:
                return args[0]
            if "value" in kwargs:
                return kwargs["value"]
            return "0.0"
        # Nested: strategy_oca_reduce is not a call on broker
        if method.startswith("oca_") or method.startswith("commission_"):
            # Constants used as bare names rarely appear as calls
            const = method.split("_")[-1]
            return repr(const)
        if method.startswith("risk_"):
            return self._emit_strategy_risk_call(method, args, kwargs)
        if method == "default_entry_qty":
            # strategy.default_entry_qty(series) → default size stub
            return "1.0"
        if method in {"long", "short"}:
            return repr(method)
        # strategy.opentrades.entry_price(n) etc. (see visit_Call)
        if method.startswith("opentrades_") or method.startswith("closedtrades_"):
            return self._emit_strategy_trade_query(method, args, kwargs)

        # Map method names
        broker_method = {
            "entry": "entry",
            "close": "close",
            "close_all": "close_all",
            "order": "order",
            "cancel": "cancel",
            "cancel_all": "cancel_all",
            "exit": "close",  # simplify exit → close
        }.get(method, None)
        if broker_method is None:
            return ""

        # positional → named where possible (Pine names)
        names_by_method = {
            "entry": ("id", "direction", "qty", "limit", "stop", "comment"),
            "close": ("id", "qty", "comment"),
            "close_all": ("comment",),
            "order": ("id", "direction", "qty", "limit", "stop", "oca_name", "oca_type", "comment"),
            "cancel": ("id",),
            "cancel_all": (),
        }
        # Pine strategy.exit(id, from_entry, qty, qty_percent, profit, limit, loss, stop,
        # trail_price, trail_points, trail_offset, …)
        # First positional is the *exit order* name (→ comment), not the position id.
        # Always emit from_entry= so market exits filter multi-leg open size too
        # (broker only treats bare id= as from_entry when stop/limit/trail make is_exit).
        if method == "exit":
            param_names: tuple[str, ...] = (
                "_exit_id",
                "from_entry",
                "qty",
                "qty_percent",
                "profit",
                "limit",
                "loss",
                "stop",
                "trail_price",
                "trail_points",
                "trail_offset",
            )
        else:
            param_names = names_by_method.get(broker_method, ())

        # Collect into ordered dict so kwargs never emit duplicate keys
        seen: dict[str, str] = {}
        for i, a in enumerate(args):
            if i < len(param_names):
                seen[param_names[i]] = a
        for k, v in kwargs.items():
            key = k
            if method == "exit" and key == "id":
                # keyword id= is the exit order name, not the position id
                key = "_exit_id"
            # from_entry stays from_entry (positional + kwarg) — do not remap to id
            seen[key] = v  # later wins

        if method == "exit":
            exit_id = seen.pop("_exit_id", None)
            if exit_id is not None and "comment" not in seen:
                seen["comment"] = exit_id

        # Do not default price=float(close) — begin_bar already set _mark=close.
        # Explicit price= from user kwargs still passes through via ``seen``.
        parts = [f"{k}={v}" for k, v in seen.items()]
        return f"__strategy.{broker_method}({', '.join(parts)})"

    def _emit_strategy_risk_call(self, method: str, args: list[str], kwargs: dict[str, str]) -> str:
        """Emit ``strategy.risk.*`` when broker supports it; else silent no-op.

        Wired (state + enforcement on entry; interpret-aligned halt cascade):
        - ``allow_entry_in`` → ``__strategy.risk_allow_entry_in``
        - ``max_position_size`` → ``__strategy.risk_max_position_size``
        - ``max_drawdown`` → ``__strategy.risk_max_drawdown`` (abs or % of peak)
        - ``max_cons_loss_days`` → ``__strategy.risk_max_cons_loss_days``
        - ``max_intraday_loss`` → ``__strategy.risk_max_intraday_loss``
        - ``max_intraday_filled_orders`` → ``__strategy.risk_max_intraday_filled_orders``
        """
        self.object_mode = True
        self.uses_strategy = True
        risk = method[len("risk_") :]
        if risk == "allow_entry_in":
            val = args[0] if args else kwargs.get("value", repr("all"))
            return f"__strategy.risk_allow_entry_in({val})"
        if risk == "max_position_size":
            # positional percent or keyword percent=
            val = args[0] if args else kwargs.get("percent", kwargs.get("value", "None"))
            return f"__strategy.risk_max_position_size({val})"
        if risk == "max_drawdown":
            val = args[0] if args else kwargs.get("value", "None")
            rtype = args[1] if len(args) > 1 else kwargs.get("type", repr("absolute"))
            return f"__strategy.risk_max_drawdown({val}, {rtype})"
        if risk == "max_cons_loss_days":
            days = args[0] if args else kwargs.get("days", kwargs.get("value", "None"))
            return f"__strategy.risk_max_cons_loss_days({days})"
        if risk == "max_intraday_loss":
            val = args[0] if args else kwargs.get("percent", kwargs.get("value", "None"))
            rtype = args[1] if len(args) > 1 else kwargs.get("type", repr("percent"))
            # strategy.cash is also the free-capital series; emit the qty-type sentinel.
            if rtype in {"__strategy.cash", "strategy.cash"}:
                rtype = repr("cash")
            return f"__strategy.risk_max_intraday_loss({val}, {rtype})"
        if risk == "max_intraday_filled_orders":
            val = args[0] if args else kwargs.get("max_orders", kwargs.get("value", kwargs.get("max", "None")))
            return f"__strategy.risk_max_intraday_filled_orders({val})"
        return ""  # remaining risk.* still no-op on compile path

    def _emit_strategy_trade_query(self, method: str, args: list[str], kwargs: dict[str, str]) -> str:
        """Emit strategy.opentrades.* / strategy.closedtrades.* from broker records.

        Real fields when data exists on ``CompileStrategyBroker`` (open_legs /
        closed_trade_records), including per-trade comments and approximate
        max_drawdown / max_runup (OHLC MTM extremes).
        """
        self.object_mode = True
        self.uses_strategy = True
        idx = args[0] if args else kwargs.get("trade_num", kwargs.get("trade_index", "0"))
        if method.startswith("opentrades_"):
            attr = method[len("opentrades_") :]
            real = {
                "size": "opentrades_size",
                "entry_price": "opentrades_entry_price",
                "entry_id": "opentrades_entry_id",
                "entry_bar_index": "opentrades_entry_bar_index",
                "entry_time": "opentrades_entry_time",
                "commission": "opentrades_commission",
                "profit": "opentrades_profit",
                "entry_comment": "opentrades_entry_comment",
                "max_drawdown": "opentrades_max_drawdown",
                "max_runup": "opentrades_max_runup",
            }
            if attr in real:
                return f"__strategy.{real[attr]}({idx})"
            if attr in ("comment",):
                return f"__strategy.opentrades_entry_comment({idx})"
            return "0.0"
        if method.startswith("closedtrades_"):
            attr = method[len("closedtrades_") :]
            real = {
                "profit": "closedtrades_profit",
                "size": "closedtrades_size",
                "entry_price": "closedtrades_entry_price",
                "exit_price": "closedtrades_exit_price",
                "commission": "closedtrades_commission",
                "entry_id": "closedtrades_entry_id",
                "exit_id": "closedtrades_exit_id",
                "entry_bar_index": "closedtrades_entry_bar_index",
                "exit_bar_index": "closedtrades_exit_bar_index",
                "entry_time": "closedtrades_entry_time",
                "exit_time": "closedtrades_exit_time",
                "entry_comment": "closedtrades_entry_comment",
                "exit_comment": "closedtrades_exit_comment",
                "max_drawdown": "closedtrades_max_drawdown",
                "max_runup": "closedtrades_max_runup",
            }
            if attr in real:
                return f"__strategy.{real[attr]}({idx})"
            if attr in ("comment",):
                return f"__strategy.closedtrades_entry_comment({idx})"
            return "0.0"
        return "0.0"

    def _emit_udt_new(self, type_name: str, node: ast.Call) -> str:
        """Construct a UDT as an ordered-field dict (object mode only)."""
        self.object_mode = True
        fields = self.udt_types.get(type_name, [])
        defaults = self.udt_field_defaults.get(type_name, {})
        positional: list[str] = []
        named: dict[str, str] = {}
        for arg in node.args:
            if hasattr(arg, "value"):
                expr = self.visit(arg.value)
            else:
                expr = self.visit(arg)
            name = getattr(arg, "name", None)
            if name:
                named[str(name)] = expr
            else:
                positional.append(expr)
        items = [f"'__type__': {type_name!r}"]
        for i, f in enumerate(fields):
            # Keyword binds by field name and wins over the same-index
            # positional; omitted fields use the type default.
            if f in named:
                v = named[f]
            elif i < len(positional):
                v = positional[i]
            else:
                v = defaults.get(f, "np.nan")
            items.append(f"{f!r}: {v}")
        return "{" + ", ".join(items) + "}"

    def _emit_map(self, func_name: str, args: list[str], kwargs: dict[str, str]) -> str:
        """Lower map.* to dict operations (object mode)."""
        ra = self._resolve_args
        if func_name == "map_new":
            return "{}"
        if func_name == "map_put":
            a = ra(args, kwargs, ("id", "key", "value"))
            if len(a) >= 3:
                return f"{a[0]}.__setitem__({a[1]}, {a[2]})"
            return ""
        if func_name == "map_get":
            a = ra(
                args,
                kwargs,
                ("id", "key", "na_value"),
                aliases={"default": "na_value"},
            )
            if len(a) >= 2:
                default = a[2] if len(a) >= 3 else "np.nan"
                return f"{a[0]}.get({a[1]}, {default})"
            return "np.nan"
        if func_name == "map_contains":
            a = ra(args, kwargs, ("id", "key"))
            if len(a) >= 2:
                return f"({a[1]} in {a[0]})"
            return "False"
        if func_name == "map_remove":
            a = ra(args, kwargs, ("id", "key"))
            if len(a) >= 2:
                return f"{a[0]}.pop({a[1]}, None)"
            return "None"
        if func_name == "map_clear":
            a = ra(args, kwargs, ("id",))
            return f"{a[0]}.clear()" if a else ""
        if func_name == "map_size":
            a = ra(args, kwargs, ("id",))
            return f"len({a[0]})" if a else "0"
        if func_name == "map_keys":
            a = ra(args, kwargs, ("id",))
            return f"list({a[0]}.keys())" if a else "[]"
        if func_name == "map_values":
            a = ra(args, kwargs, ("id",))
            return f"list({a[0]}.values())" if a else "[]"
        if func_name == "map_copy":
            a = ra(args, kwargs, ("id",))
            return f"dict({a[0]})" if a else "{}"
        if func_name == "map_put_all":
            a = ra(args, kwargs, ("id", "id2"))
            if len(a) >= 2:
                return f"map_put_all({a[0]}, {a[1]})"
            return a[0] if a else "{}"
        return f"{func_name}({', '.join(args)})" if args else "np.nan"

    @staticmethod
    def _literal_str(expr: str, default: str = "") -> str:
        """Best-effort unquote a compiled string expression to a Python str.

        Used for hline titles at emit time (series map keys). Dynamic title
        expressions fall back to ``default`` when not a simple quoted literal.
        """
        if not expr:
            return default
        e = expr.strip()
        if len(e) >= 2 and e[0] == e[-1] and e[0] in "\"'":
            inner = e[1:-1]
            return inner if inner else default
        # Match historical plot() title extraction for odd shapes.
        stripped = e.strip("\"'")
        return stripped if stripped else default

    @staticmethod
    def _fold_const(expr: Any) -> Any:
        """Fold a generated expression string to a literal int/float/str/bool.

        Returns the Python value for pure literals ("#ff0000", 2, -1.5, True),
        Pine display.* constants (display.data_window → 2),
        else None (dynamic expressions, non-scalars, oversized text).
        """
        if isinstance(expr, bool) or isinstance(expr, (int, float)):
            return expr
        if not isinstance(expr, str):
            return None
        s = expr.strip()
        if not s or len(s) > _MAX_FOLD_EXPR_LEN:
            return None
        # Resolve Pine display.* token constants.
        pine_const = _PINE_DISPLAY_CONSTANTS.get(s)
        if pine_const is not None:
            return pine_const
        # Handle addition expressions for display bitfield (e.g. display.pane + display.data_window).
        if "+" in s or "|" in s:
            parts = [p.strip() for p in s.replace("|", "+").split("+")]
            total = 0
            all_resolved = True
            for part in parts:
                val = _PINE_DISPLAY_CONSTANTS.get(part)
                if val is not None:
                    total |= val
                else:
                    all_resolved = False
                    break
            if all_resolved:
                return total
        try:
            v = py_ast.literal_eval(s)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            return None
        return v if isinstance(v, (bool, int, float, str)) else None

    @staticmethod
    def _coerce_folded_attr(name: str, value: Any) -> Any:
        """Map a folded literal to its AXIS wire form (None → omit).

        Mirrors interpret-mode ``extract_wire_meta`` coercion so
        interpret↔compile plot_meta values match; style keeps the
        evaluator's canonical ``style_*`` tag form.
        """
        coerced: Any = None
        if name == "style":
            # Emit-site style exprs arrive as repr'd attrs of the plot
            # namespace ('style_histogram' / 'plot.style_histogram').
            sval = str(value).replace("plot.", "")
            if sval and sval not in ("line", "style_line"):
                coerced = sval
        elif name == "display":
            iv: int | None = None
            if isinstance(value, (int, float)):
                iv = int(value)
            elif isinstance(value, str):
                iv = _PINE_DISPLAY_CONSTANTS.get(value) or _PINE_DISPLAY_CONSTANTS.get(value.lower())
            if iv is not None and iv != 15:
                coerced = iv
        elif name in WIRE_INT_PARAMS or name == "linewidth":
            if not isinstance(value, bool) and isinstance(value, (int, float)):
                default = WIRE_DEFAULTS.get(name, 1 if name == "linewidth" else 0)
                iv = _fold_int_attr(value, default)
                if iv != default:
                    coerced = iv
        elif name in WIRE_FLOAT_PARAMS:
            try:
                fv = float(value)
            except (TypeError, ValueError):
                fv = float("nan")
            if not math.isnan(fv) and fv != WIRE_DEFAULTS.get(name, 0.0):
                coerced = fv
        elif name in WIRE_BOOL_PARAMS and isinstance(value, (bool, int, float)):
            coerced = bool(value)
        elif name in ("color", "linestyle") and isinstance(value, str) and value.strip():
            # hline visual metadata: object mode stores the visited string in
            # __drawings and the host backfills plot_meta from it. Keep the same
            # form here so numeric synthesis matches object mode.
            coerced = value.strip()
        return coerced

    def _collect_plot_attrs(self, kind: str, args: list[str], kwargs: dict[str, str]) -> dict[str, Any]:
        """Constant-folded AXIS plot attrs for one emit-site call.

        Kwarg-first resolution with canonical positional fallbacks; dynamic
        expressions fold to None and are skipped (defaults never emitted).
        """
        out: dict[str, Any] = {}
        for name in _PLOT_ATTR_SPECS.get(kind, ()):
            raw = kwargs.get(name)
            if raw is None:
                idx = param_index(kind, name)
                if idx < 0:
                    idx = _PLOT_ATTR_FALLBACK_IDX.get(name, -1)
                if idx < 0 or len(args) <= idx:
                    continue
                raw = args[idx]
            value = self._fold_const(raw)
            if value is None or value == "":
                continue
            coerced = self._coerce_folded_attr(name, value)
            if coerced is not None:
                out[name] = coerced
        return out

    @staticmethod
    def _is_plot_or_hline_call(node: Any) -> bool:
        if node is None or not isinstance(node, ast.Call):
            return False
        f = node.func
        if isinstance(f, ast.Specialize):
            f = f.value
        return isinstance(f, ast.Name) and f.id in ("plot", "hline")

    def _bind_plot_var(self, name: str, value_node: Any) -> None:
        if not name or not self.plots or not self._is_plot_or_hline_call(value_node):
            return
        last = self.plots[-1]
        if last.get("kind") not in (None, "plot", "hline"):
            return
        title = last.get("title")
        if title:
            self._plot_var_titles[name] = str(title)

    def _resolve_fill_plot_titles(self, arg_nodes: list[Any], node: Any) -> tuple[str | None, str | None]:
        """Map fill(plot1, plot2) args to packed plot()/hline() titles."""
        named: dict[str, Any] = {}
        for arg in getattr(node, "args", []) or []:
            key = getattr(arg, "name", None)
            if key in ("plot1", "plot2"):
                named[str(key)] = arg.value if hasattr(arg, "value") else arg

        def from_node(n: Any) -> str | None:
            if n is None:
                return None
            if isinstance(n, ast.Name):
                return self._plot_var_titles.get(n.id)
            return None

        t1 = from_node(named.get("plot1") or (arg_nodes[0] if arg_nodes else None))
        t2 = from_node(named.get("plot2") or (arg_nodes[1] if len(arg_nodes) > 1 else None))
        call_nodes = [
            n
            for n in (
                named.get("plot1") or (arg_nodes[0] if arg_nodes else None),
                named.get("plot2") or (arg_nodes[1] if len(arg_nodes) > 1 else None),
            )
            if self._is_plot_or_hline_call(n)
        ]
        recent = [
            str(p.get("title")) for p in self.plots if p.get("kind") in (None, "plot", "hline") and p.get("title")
        ]
        call_titles = recent[-len(call_nodes) :] if call_nodes else []
        ci = 0
        used: set[str] = {t for t in (t1, t2) if t}

        def edge(resolved: str | None, n: Any) -> str | None:
            nonlocal ci
            if resolved:
                return resolved
            if self._is_plot_or_hline_call(n) and ci < len(call_titles):
                t = call_titles[ci]
                ci += 1
                if t and t not in used:
                    used.add(t)
                    return t
            for t in reversed(recent):
                if t not in used:
                    used.add(t)
                    return t
            return None

        n1 = named.get("plot1") or (arg_nodes[0] if arg_nodes else None)
        n2 = named.get("plot2") or (arg_nodes[1] if len(arg_nodes) > 1 else None)
        return edge(t1, n1), edge(t2, n2)

    def _unique_plot_title(self, title: str) -> str:
        """Return a series key unused by already-registered plots (hline_2, …)."""
        existing = {p.get("title") for p in self.plots}
        if title not in existing:
            return title
        base = title
        suffix = 2
        while f"{base}_{suffix}" in existing:
            suffix += 1
        return f"{base}_{suffix}"

    def _note_visual_series(self) -> int:
        """Advance interpret-style visual capture index; return the prior slot."""
        i = self._visual_plot_i
        self._visual_plot_i = i + 1
        return i

    def _emit_drawing_set(self, func_name: str, args: list[str], kwargs: dict[str, str]) -> str:
        """Emit a drawing update event for label/line/box/table/polyline set_*.

        Records the mutator on ``__drawings`` so object-mode runs don't NameError.
        First arg is the handle from ``*.new`` when available.
        """
        target = args[0] if args else "None"
        rest = args[1:] if len(args) > 1 else []
        parts = [
            "'kind': 'set'",
            f"'method': {func_name!r}",
            f"'target': {target}",
            "'bar': __bar_idx",
        ]
        if rest:
            parts.append(f"'args': [{', '.join(rest)}]")
        for k, v in kwargs.items():
            parts.append(f"{k!r}: {v}")
        return f"__drawings.append({{{', '.join(parts)}}})"

    # ---------------------------------------------------------------- exprs

    def _emit_drawing(self, func_name: str, args: list[str], kwargs: dict[str, str]) -> str:
        """Append a drawing/plotstyle event to ``__drawings``; return handle dict.

        Forces object mode. ``*_new`` / ``hline`` return a handle so later
        ``set_*`` and ``safe_float(handle)`` soft-fail to na.
        """
        kind = func_name.replace("_new", "").replace("_delete", "")
        if kind in ("line_fill", "linefill"):
            kind = "linefill"
        if func_name.endswith("_delete"):
            # Record delete on __drawings so fold_compile_drawing_mutations can
            # drop the target handle (shared identity from *.new).
            target = args[0] if args else "None"
            parts = [
                "'kind': 'delete'",
                f"'method': {func_name!r}",
                f"'target': {target}",
                "'bar': __bar_idx",
            ]
            return f"__drawings.append({{{', '.join(parts)}}})"
        # Build event dict
        parts = [f"'kind': {kind!r}", "'bar': __bar_idx"]
        # positional common patterns
        if kind == "hline":
            parts.append(f"'price': {args[0] if args else 'np.nan'}")
            if "title" in kwargs:
                parts.append(f"'title': {kwargs['title']}")
            elif len(args) > 1:
                parts.append(f"'title': {args[1]}")
            if "color" in kwargs:
                parts.append(f"'color': {kwargs['color']}")
            elif len(args) > 2:
                parts.append(f"'color': {args[2]}")
        elif kind == "bgcolor":
            parts.append(f"'color': {args[0] if args else 'None'}")
            if "title" in kwargs:
                parts.append(f"'title': {kwargs['title']}")
            elif len(args) > 1:
                # Prefer a string positional (title=); skip numeric offset.
                if self._literal_str(args[1], default=""):
                    parts.append(f"'title': {args[1]}")
            self._note_visual_series()
        elif kind == "barcolor":
            parts.append(f"'color': {args[0] if args else 'None'}")
            if "title" in kwargs:
                parts.append(f"'title': {kwargs['title']}")
            self._note_visual_series()
        elif kind == "label":
            parts.append(f"'x': {args[0] if args else '__bar_idx'}")
            parts.append(f"'y': {args[1] if len(args) > 1 else 'np.nan'}")
            parts.append(f"'text': {args[2] if len(args) > 2 else repr('')}")
            if "color" in kwargs:
                parts.append(f"'color': {kwargs['color']}")
        elif kind == "line":
            for i, key in enumerate(("x1", "y1", "x2", "y2")):
                parts.append(f"'{key}': {args[i] if i < len(args) else 'np.nan'}")
            if "color" in kwargs:
                parts.append(f"'color': {kwargs['color']}")
            elif len(args) > 5:
                parts.append(f"'color': {args[5]}")
        elif kind == "box":
            for i, key in enumerate(("left", "top", "right", "bottom")):
                parts.append(f"'{key}': {args[i] if i < len(args) else 'np.nan'}")
            if "bgcolor" in kwargs:
                parts.append(f"'bgcolor': {kwargs['bgcolor']}")
            if "border_color" in kwargs:
                parts.append(f"'border_color': {kwargs['border_color']}")
            if "color" in kwargs:
                parts.append(f"'color': {kwargs['color']}")
        elif kind == "polyline":
            parts.append(f"'points': {args[0] if args else '[]'}")
            parts.append(f"'closed': {args[1] if len(args) > 1 else 'False'}")
            if "color" in kwargs:
                parts.append(f"'color': {kwargs['color']}")
            elif len(args) > 3:
                parts.append(f"'color': {args[3]}")
        elif kind == "linefill":
            parts.append(f"'line1': {args[0] if args else 'None'}")
            parts.append(f"'line2': {args[1] if len(args) > 1 else 'None'}")
            if "color" in kwargs:
                parts.append(f"'color': {kwargs['color']}")
            elif len(args) > 2:
                parts.append(f"'color': {args[2]}")
        elif kind == "table":
            # Pine ``table.new(position, columns, rows, bgcolor, frame_color, …)``.
            parts.append(f"'position': {args[0] if args else repr('top_right')}")
            parts.append(f"'columns': {args[1] if len(args) > 1 else 0}")
            parts.append(f"'rows': {args[2] if len(args) > 2 else 0}")
            if "bgcolor" not in kwargs and len(args) > 3:
                parts.append(f"'bgcolor': {args[3]}")
            if "frame_color" not in kwargs and len(args) > 4:
                parts.append(f"'frame_color': {args[4]}")
            if "frame_width" not in kwargs and len(args) > 5:
                parts.append(f"'frame_width': {args[5]}")
            if "border_color" not in kwargs and len(args) > 6:
                parts.append(f"'border_color': {args[6]}")
            if "border_width" not in kwargs and len(args) > 7:
                parts.append(f"'border_width': {args[7]}")
        elif kind in ("plotbar", "plotcandle"):
            for i, key in enumerate(("open", "high", "low", "close")):
                parts.append(f"'{key}': {args[i] if i < len(args) else 'np.nan'}")
            if "title" in kwargs:
                parts.append(f"'title': {kwargs['title']}")
            elif len(args) > 4:
                parts.append(f"'title': {args[4]}")
            if "color" in kwargs:
                parts.append(f"'color': {kwargs['color']}")
            elif len(args) > 5:
                parts.append(f"'color': {args[5]}")
            self._note_visual_series()
        elif kind in ("plotshape", "plotchar", "plotarrow"):
            parts.append(f"'series': {args[0] if args else 'np.nan'}")
            if "title" in kwargs:
                parts.append(f"'title': {kwargs['title']}")
            elif len(args) > 1:
                parts.append(f"'title': {args[1]}")
            if kind in ("plotshape", "plotchar"):
                self._note_visual_series()
        elif kind == "fill":
            parts.append(f"'plot1': {args[0] if args else 'None'}")
            parts.append(f"'plot2': {args[1] if len(args) > 1 else 'None'}")
            if "title" in kwargs:
                parts.append(f"'title': {kwargs['title']}")
            elif len(args) > 3:
                parts.append(f"'title': {args[3]}")
            if "color" in kwargs:
                parts.append(f"'color': {kwargs['color']}")
            elif len(args) > 2:
                parts.append(f"'color': {args[2]}")
        else:
            for i, a in enumerate(args[:6]):
                parts.append(f"'arg{i}': {a}")
        for k, v in kwargs.items():
            if k not in ("title", "color"):
                parts.append(f"{k!r}: {v}")
        if kind in _VISUAL_EVENT_FOLD_KINDS:
            # Constant wire params fold to literals here (their plot_meta is
            # built from these events, not visitor.plots). Appended after raw
            # kwargs so folded values win duplicate keys; dynamic exprs stay
            # untouched above (merge-side coercion skips non-integers).
            for name, val in self._collect_plot_attrs(kind, args, kwargs).items():
                parts.append(f"{name!r}: {val!r}")
        event = f"{{{', '.join(parts)}}}"
        # Object constructors + hline return a handle dict so later set_* /
        # float(handle) can reference it (float → na via safe_float).
        if func_name.endswith("_new") or func_name == "hline":
            return f"(__drawings.append(__d := {event}) or __d)"
        return f"(__drawings.append(__d := {event}) or __d)"

    def _na_wrap_num(self, expr: str) -> str:
        """Coerce possible ``None`` operands to float for object-mode arithmetic.

        Numeric njit path leaves exprs bare (float64 / nan only — never None).
        Object mode uses :func:`na_num` (None→nan, identity for float/int).
        """
        if not self.object_mode:
            return expr
        if not isinstance(expr, str):
            return expr
        e = expr.strip()
        if not e or e == "np.nan":
            return expr
        # Pine ``na`` lowers to Python ``None`` — must wrap (not a numeric literal)
        if e == "None":
            return "np.nan"
        if e in ("True", "False", "__bar_idx", "n_bars"):
            return expr
        if e.startswith("na_num(") or e.startswith("safe_float(") or e.startswith("safe_int("):
            return expr
        # Pure numeric / bool literals (not None) need no wrap
        if e not in ("None",) and self._is_numeric_or_bool_literal(e):
            return expr
        return f"na_num({expr})"

    def visit_BinOp(self, node: ast.BinOp):
        left = self.visit(node.left)
        right = self.visit(node.right)
        left_str = self._is_stringy_value(node.left) or self._looks_like_string_expr(left)
        right_str = self._is_stringy_value(node.right) or self._looks_like_string_expr(right)
        # Numeric array / numba results must never be treated as strings —
        # but only when the AST side is not actually stringy (color series).
        left_num = self._looks_like_numeric_expr(left) and not left_str
        right_num = self._looks_like_numeric_expr(right) and not right_str
        # Color/string arithmetic only when a side is stringy and not both clearly numeric
        # (false-positive stringy on `basis_arr[i] + dev` must stay numeric).
        if (left_str or right_str) and not (left_num and right_num):
            self.object_mode = True
            # Pine string + anything → string concat (never float + str TypeError)
            if isinstance(node.op, ast.Add) and (left_str or right_str):
                return f"(str({left}) + str({right}))"
        # UDF params without a string annotation (``greet(name, greeting=0)``).
        # Bare identifiers are classified numeric (``dev + basis``), so always
        # use pine_add for Name+Name inside a function.
        if (
            isinstance(node.op, ast.Add)
            and self.in_function
            and isinstance(node.left, ast.Name)
            and isinstance(node.right, ast.Name)
        ):
            self.object_mode = True
            return f"pine_add({left}, {right})"
            # Prefer numeric if only one side is stringy and op is not Add
            if (left_num or right_num) and not (left_str and right_str):
                pass  # fall through to numeric for non-Add
            else:
                # Sub/Mult/Div/Mod on strings or colors → na
                return "np.nan"
        # Object-mode: None (Pine na) must not raise TypeError on +/*/-/…
        left = self._na_wrap_num(left)
        right = self._na_wrap_num(right)
        # Pine division by zero → na (not Python ZeroDivisionError).
        # Use helpers so side-effecting RHS (numba_*_inc) is not evaluated twice
        # when the zero-check re-embeds the expression (CMF: sum(vol) / sum(vol)).
        if isinstance(node.op, ast.Div):
            return f"numba_safe_div({left}, {right})"
        if isinstance(node.op, ast.Mod):
            # Promote before the call so nopython sees float64. Numba's
            # integer np.fmod is wrong (-7 % 3 → 0); the helper also casts.
            return f"numba_safe_mod((({left}) + 0.0), (({right}) + 0.0))"
        op = {
            ast.Add: "+",
            ast.Sub: "-",
            ast.Mult: "*",
        }.get(type(node.op), "+")
        return f"({left} {op} {right})"

    @staticmethod
    def _looks_like_numeric_expr(val: str) -> bool:
        """True when visited expr is clearly a numeric series/scalar."""
        if not isinstance(val, str) or not val:
            return False
        if val.startswith("numba_") or val.startswith("np.") or val.startswith("safe_float"):
            return True
        if val.endswith("_arr[__bar_idx]") or val in (
            "open_arr[__bar_idx]",
            "high_arr[__bar_idx]",
            "low_arr[__bar_idx]",
            "close_arr[__bar_idx]",
            "vol_arr[__bar_idx]",
            "__bar_idx",
            "np.nan",
            "True",
            "False",
        ):
            return True
        try:
            float(val)
            return True
        except ValueError:
            pass
        # bare local that is arithmetic-shaped
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", val):
            return True  # locals like dev, basis used in arithmetic
        return False

    def visit_Compare(self, node: ast.Compare):
        left_raw = self.visit(node.left)
        # String / color equality must stay unwrapped (na_num("A") → nan breaks
        # ``matrix.get(...) == "A"``). Numeric relational ops need None→nan.
        left_str = self._is_stringy_value(node.left) or self._looks_like_string_expr(left_raw)
        ops = []
        wrap_all_numeric = True
        raw_rights: list[str] = []
        for op, comp in zip(node.ops, node.comparators, strict=False):
            op_str = {
                ast.Gt: ">",
                ast.Lt: "<",
                ast.GtE: ">=",
                ast.LtE: "<=",
                ast.Eq: "==",
                ast.NotEq: "!=",
            }.get(type(op), "==")
            right_raw = self.visit(comp)
            right_str = self._is_stringy_value(comp) or self._looks_like_string_expr(right_raw)
            if left_str or right_str or isinstance(op, (ast.Eq, ast.NotEq)):
                # Eq/NotEq: only wrap when neither side looks stringy and both
                # look numeric (or unknown) — still avoid wrapping pure strings.
                if left_str or right_str:
                    wrap_all_numeric = False
            raw_rights.append((op_str, right_raw, right_str))
        if wrap_all_numeric and not left_str:
            # Relational (and non-string Eq): na-safe numeric compare.
            # Pine: any comparison with na is False except na==na (True).
            # IEEE ``x != nan`` is True — wrong for pyramid_entry etc.
            left = self._na_wrap_num(left_raw)
            parts: list[str] = []
            for op_str, right_raw, right_str in raw_rights:
                if right_str:
                    right = right_raw
                    parts.append(f"({left} {op_str} {right})")
                else:
                    right = self._na_wrap_num(right_raw)
                    if op_str == "==":
                        # Operator ``==`` is false when either side is na,
                        # including ``na == na``. Switch arms use numba_pine_eq,
                        # where an na subject matches an na pattern.
                        parts.append(f"(({left}) == ({right}))")
                    elif op_str == "!=":
                        parts.append(f"numba_pine_ne({left}, {right})")
                    else:
                        parts.append(f"({left} {op_str} {right})")
            if len(parts) == 1:
                return parts[0]
            return "(" + " and ".join(parts) + ")"
        left = left_raw
        for op_str, right_raw, _rs in raw_rights:
            ops.append(f" {op_str} {right_raw}")
        return f"({left}{''.join(ops)})"

    def visit_Constant(self, node: ast.Constant):
        if isinstance(node.value, str):
            return repr(node.value)
        if node.value is None:
            return "None"
        if isinstance(node.value, bool):
            return "True" if node.value else "False"
        return str(node.value)

    def visit_Expr(self, node: ast.Expr):
        prev = getattr(self, "_stmt_expr", False)
        self._stmt_expr = True
        try:
            return self.visit(node.value)
        finally:
            self._stmt_expr = prev

    @staticmethod
    def _safe_history_offset(offset_expr: str) -> str:
        """Coerce a series-history offset to int.

        ``ta.highestbars`` / ``lowestbars`` (and ``math.abs`` of them) return
        float64; Numba rejects float array indices. NaN becomes ``-1`` (not
        ``0``) so a ``na`` offset is not the current bar. Negative offsets
        stay negative. ``int(nan)`` is not evaluated.
        """
        return f"(-1 if ({offset_expr}) != ({offset_expr}) else int({offset_expr}))"

    def _history_subscript(self, base: str, offset_expr: str) -> str:
        """Emit ``base[bar - offset]``. ``na`` and negative offsets are na.

        In-range non-negative offsets stay. A negative offset must not read
        a future bar when ``bar - offset`` is still inside the array.
        """
        off = self._safe_history_offset(offset_expr)
        # idx = bar - offset; require offset >= 0 and 0 <= idx < len(base)
        return (
            f"({base}[__bar_idx - ({off})] "
            f"if (({off}) >= 0 and __bar_idx >= ({off}) and (__bar_idx - ({off})) < len({base})) "
            f"else np.nan)"
        )

    @staticmethod
    def _is_numeric_or_bool_literal(expr: str) -> bool:
        s = expr.strip()
        if s in ("True", "False", "None", "np.nan"):
            return True
        return bool(re.fullmatch(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", s))

    @staticmethod
    def _is_series_array_base(expr: str) -> bool:
        """True when *expr* is a full series buffer (with or without bar index)."""
        if expr.endswith("[__bar_idx]"):
            return True
        if expr in (
            "open_arr",
            "high_arr",
            "low_arr",
            "close_arr",
            "vol_arr",
            "time_arr",
        ):
            return True
        # Allocated user series: foo_arr (not foo_arr[i] Python list indexing)
        if expr.endswith("_arr") and "[" not in expr:
            return True
        return False

    @staticmethod
    def _is_chart_security_symbol(sym: str) -> bool:
        """True when the security symbol is clearly the host chart (same-symbol).

        Runtime/foreign string tickers (``UPVOL.NY``, ``ESD_FACTSET``, series
        of exchange codes) must not passthrough chart OHLCV.

        Compile lowers ``syminfo.ticker`` / ``tickerid`` / ``root`` / bare
        ``tickerid`` to the string literal ``'SYMBOL'`` / ``\"SYMBOL\"`` (see
        attr/name stubs). Treat those placeholders as chart identity so
        same-symbol simple OHLCV ``request.security`` / ``security`` passthrough
        matches interpret (and ``test_request_security_syminfo_time_stubs`` /
        ``test_bare_security_passthrough``).
        """
        if not isinstance(sym, str):
            return False
        s = sym.strip()
        if not s:
            return False
        # syminfo.ticker / tickerid / root lowered as chart identity strings
        if "syminfo" in s.lower() and any(k in s for k in ("ticker", "tickerid", "root", "prefix")):
            return True
        # Runtime-injected chart identity helpers (bare or wrapped in str())
        if "chart_ticker" in s:
            return True
        # Bare chart placeholders occasionally emitted
        if s in (
            "''",
            '""',
            "None",
            "np.nan",
            "syminfo_ticker",
            "syminfo_tickerid",
        ):
            return True
        # Quoted empty
        if re.fullmatch(r"['\"]['\"]", s):
            return True
        # Unquoted or quoted SYMBOL placeholder from syminfo/tickerid stubs
        if s in ("SYMBOL", "'SYMBOL'", '"SYMBOL"'):
            return True
        if re.fullmatch(r"['\"]SYMBOL['\"]", s):
            return True
        # Heikin-Ashi of the chart is still same-symbol (transformed OHLCV)
        if CompilerVisitor._is_heikinashi_security_symbol(s):
            return True
        return False

    def _security_unpack_symbol_is_foreign(self, sym_node: Any) -> bool:
        """True when a security unpack symbol is not host chart / HA.

        Destructure ``[o,h,l,c] = request.security("UPVOL.NY", …, [open,…])``
        used to visit the expression tuple and store chart OHLCV. Foreign
        tickers must emit ``na`` (same policy as ``visit_Call``).
        """
        if sym_node is None:
            return False
        if self._ast_is_heikinashi_ticker(sym_node):
            return False
        try:
            sym_code = str(self.visit(sym_node) or "")
        except Exception:
            return True
        if self._is_heikinashi_security_symbol(sym_code):
            return False
        return not self._is_chart_security_symbol(sym_code)

    @staticmethod
    def _is_heikinashi_security_symbol(sym: str) -> bool:
        """True when compile lowered ``ticker.heikinashi(...)`` to HA marker."""
        if not isinstance(sym, str):
            return False
        s = sym.strip()
        if s in ("__HEIKINASHI__", "'__HEIKINASHI__'", '"__HEIKINASHI__"'):
            return True
        if re.fullmatch(r"['\"]__HEIKINASHI__['\"]", s):
            return True
        # str(…) form sometimes wraps the marker
        if "__HEIKINASHI__" in s and "HA(" not in s.upper():
            return True
        return False

    def _ensure_heikinashi_arrays(self) -> None:
        """Allocate ha_open/high/low/close series for Heikin-Ashi security."""
        self.needs_heikinashi = True
        for name in ("ha_open_arr", "ha_high_arr", "ha_low_arr", "ha_close_arr"):
            self.arrays.add(name)

    def _use_time_close(self) -> str:
        """Chart ``time_close`` as a real series (next bar open; last + 1D)."""
        self.needs_time_close = True
        self.arrays.add("time_close_arr")
        return "time_close_arr[__bar_idx]"

    def _emit_time_or_close(self, func_name: str, args: list[str], kwargs: dict[str, str]) -> str:
        """Lower ``time`` / ``time_close``. No-arg chart path stays numeric.

        A timeframe, session, timezone, or bars-back argument calls
        ``pine_time_call`` so both hosts share one bucket. ``bars_back`` is a
        chart-bar shift applied first (``pine_time_shift``); the selected
        timeframe is bucketed and then shifted by ``timeframe_bars_back``.
        Session and timezone are forwarded and then ignored; they do not abort.
        """
        close = func_name == "time_close"
        chart = self._use_time_close() if close else "time_arr[__bar_idx]"
        known = {"timeframe", "session", "timezone", "timeframe_bars_back", "bars_back"}
        unknown = [key for key in kwargs if key not in known]
        supplied = bool(args) or "timeframe" in kwargs
        tf = args[0] if args else kwargs.get("timeframe")
        session = args[1] if len(args) > 1 else kwargs.get("session")
        tz = args[2] if len(args) > 2 else kwargs.get("timezone")
        bars_back = args[3] if len(args) > 3 else kwargs.get("bars_back")
        tf_bars_back = args[4] if len(args) > 4 else kwargs.get("timeframe_bars_back")
        if len(args) > 5:
            extra: str | None = "extra arguments"
        elif unknown:
            extra = unknown[0]
        else:
            extra = None
        if (
            not supplied
            and session is None
            and tz is None
            and bars_back is None
            and tf_bars_back is None
            and extra is None
        ):
            return chart
        self.object_mode = True

        def slot(expr: str | None) -> str:
            return "None" if expr is None else expr

        flag = "True" if close else "False"
        supplied_flag = "True" if supplied else "False"
        extra_expr = "None" if extra is None else repr(extra)
        base_open = "time_arr[__bar_idx]"
        base_close = chart
        if bars_back is not None:
            base_open = f"pine_time_shift(time_arr, __bar_idx, {bars_back})"
            if close:
                base_close = f"pine_time_shift(time_close_arr, __bar_idx, {bars_back})"
        return (
            "pine_time_call("
            f"{base_open}, {slot(tf)}, {supplied_flag}, {slot(session)}, {slot(tz)}, "
            f"{slot(tf_bars_back)}, {flag}, {base_close if close else 'None'}, {extra_expr})"
        )

    def _emit_time_close_init(self, lines: list[str], indent: str = "    ") -> None:
        """Fill ``time_close_arr`` to match interpret Runtime packaging.

        Non-last bars use the next bar's open time; the last bar uses
        ``time + 86_400_000`` (interpret last-bar fallback).
        """
        if not self.needs_time_close:
            return
        lines.append(f"{indent}time_close_arr = np.empty(n_bars, dtype=np.float64)")
        lines.append(f"{indent}if n_bars > 1:")
        lines.append(f"{indent}    time_close_arr[:-1] = time_arr[1:]")
        lines.append(f"{indent}if n_bars > 0:")
        lines.append(f"{indent}    time_close_arr[-1] = time_arr[-1] + 86400000.0")

    @staticmethod
    def _map_ohlcv_expr_to_heikinashi(expr: str) -> str:
        """Rewrite chart OHLCV sample expressions to Heikin-Ashi arrays."""
        if not isinstance(expr, str):
            return expr
        e = expr.strip()
        mapping = {
            "open_arr[__bar_idx]": "ha_open_arr[__bar_idx]",
            "high_arr[__bar_idx]": "ha_high_arr[__bar_idx]",
            "low_arr[__bar_idx]": "ha_low_arr[__bar_idx]",
            "close_arr[__bar_idx]": "ha_close_arr[__bar_idx]",
            "Open_arr[__bar_idx]": "ha_open_arr[__bar_idx]",
            "High_arr[__bar_idx]": "ha_high_arr[__bar_idx]",
            "Low_arr[__bar_idx]": "ha_low_arr[__bar_idx]",
            "Close_arr[__bar_idx]": "ha_close_arr[__bar_idx]",
        }
        if e in mapping:
            return mapping[e]
        # Bare array refs (rare)
        for src, dst in (
            ("open_arr", "ha_open_arr"),
            ("high_arr", "ha_high_arr"),
            ("low_arr", "ha_low_arr"),
            ("close_arr", "ha_close_arr"),
        ):
            if e == src:
                return dst
        return e

    @staticmethod
    def _ast_is_heikinashi_ticker(node: Any) -> bool:
        """True for ``ticker.heikinashi(...)`` / bare ``heikinashi(...)`` AST."""
        if node is None:
            return False
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Specialize):
                func = func.value
            if isinstance(func, ast.Attribute) and getattr(func, "attr", None) == "heikinashi":
                return True
            if isinstance(func, ast.Name) and getattr(func, "id", None) == "heikinashi":
                return True
        return False

    @staticmethod
    def _heikinashi_bar_update_lines() -> list[str]:
        """Python lines that write ha_*_arr[__bar_idx] from chart OHLCV."""
        return [
            "_ha_c = (open_arr[__bar_idx] + high_arr[__bar_idx] + low_arr[__bar_idx] + close_arr[__bar_idx]) * 0.25",
            "if __bar_idx == 0 or np.isnan(ha_open_arr[__bar_idx - 1]):",
            "    _ha_o = (open_arr[__bar_idx] + close_arr[__bar_idx]) * 0.5",
            "else:",
            "    _ha_o = (ha_open_arr[__bar_idx - 1] + ha_close_arr[__bar_idx - 1]) * 0.5",
            "ha_open_arr[__bar_idx] = _ha_o",
            "ha_close_arr[__bar_idx] = _ha_c",
            "ha_high_arr[__bar_idx] = max(high_arr[__bar_idx], _ha_o, _ha_c)",
            "ha_low_arr[__bar_idx] = min(low_arr[__bar_idx], _ha_o, _ha_c)",
        ]

    @staticmethod
    def _security_expression_node(node: ast.Call):
        """Third positional / ``expression=`` argument of ``request.security``."""
        for arg in node.args:
            if getattr(arg, "name", None) in ("expression", "expr"):
                return arg.value if hasattr(arg, "value") else arg
        if len(node.args) >= 3:
            a2 = node.args[2]
            return a2.value if hasattr(a2, "value") else a2
        return None

    def _emit_chart_htf_security(self, node: ast.Call, args: list[str], kwargs: dict[str, str]) -> str | None:
        """Same-symbol allowlisted security → object-mode interpret HTF helper.

        Returns a Python expression calling ``compile_security_htf_value`` for
        simple OHLCV / ``close[1]`` / allowlisted ``ta.*``. ``None`` falls
        through to HA transform, chart passthrough, UDT handle, or ``np.nan``.
        """
        from pynescript.ast.evaluator.builtins.request import match_htf_offset_ast
        from pynescript.ast.evaluator.builtins.request import match_htf_ohlcv_ast
        from pynescript.ast.evaluator.builtins.request import match_htf_simple_ta_ast

        sym = args[0] if args else ""
        if self._is_heikinashi_security_symbol(sym) or not self._is_chart_security_symbol(sym):
            return None
        tf_expr = args[1] if len(args) >= 2 else (kwargs.get("timeframe") or kwargs.get("tf"))
        if not tf_expr:
            return None

        expr_ast = None
        pos: list = []
        for raw in node.args or []:
            if hasattr(raw, "name") and getattr(raw, "name", None):
                if str(raw.name) in ("expression", "expr"):
                    expr_ast = raw.value
            else:
                pos.append(raw.value if hasattr(raw, "value") else raw)
        if expr_ast is None and len(pos) >= 3:
            expr_ast = pos[2]
        if expr_ast is None:
            return None

        ta = match_htf_simple_ta_ast(expr_ast)
        off = None if ta is not None else match_htf_offset_ast(expr_ast)
        field = None if ta is not None or off is not None else match_htf_ohlcv_ast(expr_ast)
        if ta is None and off is None and field is None:
            return None

        gaps_expr = kwargs.get("gaps")
        lookahead_expr = kwargs.get("lookahead")
        if gaps_expr is None and len(args) > 3:
            gaps_expr = args[3]
        if lookahead_expr is None and len(args) > 4:
            lookahead_expr = args[4]

        def _bool_arg(expr: str | None) -> str:
            if expr is None:
                return "False"
            s = expr.strip()
            if s in ("True", "False"):
                return s
            return f"bool({s})"

        if ta is not None:
            kind = "ta"
            field_s = ta.source
            offset_i = int(ta.extra) if ta.extra is not None else 0
            ta_name: str | None = ta.name
            ta_length = int(ta.length)
        elif off is not None:
            kind = "offset"
            field_s = off.field
            offset_i = int(off.offset)
            ta_name = None
            ta_length = 0
        else:
            kind = "ohlcv"
            field_s = field or "close"
            offset_i = 0
            ta_name = None
            ta_length = 0

        self.object_mode = True
        # UDFs cannot close over execute_script_compiled locals (data_feed /
        # data_provider); record the need so the def gets trailing params and
        # call sites pass them through.
        if self.in_function and getattr(self, "_current_func_name", None):
            self.func_needs_data_feed[self._current_func_name] = True
        return (
            "compile_security_htf_value("
            f"{kind!r}, {field_s!r}, {offset_i}, {ta_name!r}, {ta_length}, "
            f"{tf_expr}, __bar_idx, "
            "open_arr, high_arr, low_arr, close_arr, vol_arr, time_arr, "
            f"{_bool_arg(gaps_expr)}, {_bool_arg(lookahead_expr)}, chart_timezone(), "
            "data_feed=data_feed, data_provider=data_provider)"
        )

    def _security_expr_is_udt(self, node: ast.Call, expr: str) -> bool:
        """True when the security expression is a UDT / object handle, not OHLCV."""
        raw = self._security_expression_node(node)
        if raw is not None:
            if isinstance(raw, ast.Name) and raw.id in self.udt_vars:
                return True
            if self._looks_like_udt_ctor(raw) or self._looks_like_udt_copy(raw):
                return True
        if self._looks_like_object_handle_expr(expr) or self._val_looks_like_udt_dict(expr):
            return True
        if expr.endswith("[__bar_idx]"):
            base = expr[: -len("[__bar_idx]")]
            name = base[: -len("_arr")] if base.endswith("_arr") else base
            if name.startswith("__user_"):
                name = name[len("__user_") :]
            if name in self.udt_vars:
                return True
        return False

    @staticmethod
    def _is_simple_security_expr(expr: str) -> bool:
        """True for chart OHLCV (current or history) safe as same-symbol stub.

        Complex expressions (UDF calls, ``ta.*``, arithmetic) must not lower as
        foreign-symbol series — that invents close-as-dividend style plots.
        """
        if not isinstance(expr, str):
            return False
        e = expr.strip()
        if not e:
            return False
        chart = r"(?:open|high|low|close|vol|hl2|hlc3|ohlc4)_arr"
        if re.fullmatch(rf"{chart}\[__bar_idx\]", e):
            return True
        # History ternary: (close_arr[__bar_idx - (off)] if … else np.nan)
        if re.match(rf"^\({chart}\[__bar_idx", e):
            return True
        return False

    def _scalar_history_fallback(self, value_expr: str, offset_expr: str) -> str:
        """History on a literal or a value that is not a per-bar numeric series.

        Literals/constants are bar-invariant → return the value when the offset
        is in range, else na. Script-level numeric calls use a temp series
        (see :meth:`visit_Subscript`). UDF calls and non-numeric values stay na
        so a float is never indexed.
        """
        off = self._safe_history_offset(offset_expr)
        if self._is_numeric_or_bool_literal(value_expr):
            return f"({value_expr} if (({off}) >= 0 and __bar_idx >= ({off})) else np.nan)"
        return "np.nan"

    def visit_Subscript(self, node: ast.Subscript):
        """Pine ``[]`` is the history operator — always route series via
        :meth:`_history_subscript` with a NaN-safe int offset. Never emit
        ``scalar[i]`` (Numba ``invalid index to scalar`` / Python TypeError).
        """
        slice_val = self.visit(node.slice)

        # --- UDF params / locals -------------------------------------------------
        if self.in_function and isinstance(node.value, ast.Name) and node.value.id in self.local_vars:
            name = node.value.id
            py = self._py_ident(name)
            if name in self.series_params:
                return self._history_subscript(py, slice_val)
            if name in self.series_locals:
                return self._history_subscript(self._series_local_arr(name), slice_val)
            # Loop counters are pure scalars — history is na
            if name in self.loop_counters:
                return self._scalar_history_fallback(py, slice_val)
            # Array / UDT handle (not a float series): int index via udt_index
            # so dict complex numbers work as ``c[0]``/``c[1]`` (real/imag).
            if (
                name in self.local_sequence_vars
                or name in self.scalar_vars
                or (name in self.param_names and name not in self.history_names_current)
            ):
                self.object_mode = True
                return f"udt_index({py}, {slice_val})"
            # Late discovery: formal used with history → series array param
            if name in self.param_names:
                self.series_params.add(name)
                return self._history_subscript(py, slice_val)
            # Assigned local without series allocation (or counter already local)
            return self._scalar_history_fallback(py, slice_val)

        # --- Script-level Name: ensure series buffer exists for history --------
        if isinstance(node.value, ast.Name):
            name = node.value.id
            if name in self.scalar_vars or name in self.map_vars:
                # Array/map handle: not a float series. History → na (array uses
                # array.get; map uses methods). Avoids float/None getitem.
                return "np.nan"
            if name in self.loop_counters:
                return self._scalar_history_fallback(
                    self._py_ident(name) if name in self.ident_map else name,
                    slice_val,
                )
            # First sight of history on a bare series name → allocate buffer
            if (
                name not in _NS
                and name not in _COLOR_NAMES
                and name
                not in (
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "na",
                    "tr",
                    "obv",
                    "hl2",
                    "hlc3",
                    "ohlc4",
                    "hlcc4",
                    "bar_index",
                    "time",
                    "timenow",
                    "time_close",
                    "true",
                    "True",
                    "false",
                    "False",
                    "PI",
                    "pi",
                )
                and name not in self.udt_types
                and f"{name}_arr" not in self.arrays
                and name not in self.string_series
            ):
                self.arrays.add(f"{name}_arr")

        arr = self.visit(node.value)

        # Series element at current bar → history on the underlying buffer
        if arr.endswith("[__bar_idx]"):
            return self._history_subscript(arr[: -len("[__bar_idx]")], slice_val)

        # Bare series array (rare; e.g. after stripping)
        if self._is_series_array_base(arr):
            return self._history_subscript(arr, slice_val)

        # None / na stubs from strategy / missing APIs
        if arr in ("None", "np.nan"):
            return "np.nan"

        # strategy.position_size[n] / avg_price[n] / closedtrades[n]
        # Live mid-bar value for offset 0; end-of-bar snapshot arrays for n≥1.
        _strat_hist = {
            "__strategy.position_size": (
                "__strategy_position_size_arr",
                "__strategy.position_size",
            ),
            "__strategy.position_avg_price": (
                "__strategy_position_avg_price_arr",
                "__strategy.position_avg_price",
            ),
            "__strategy.closed_trades": (
                "__strategy_closed_trades_arr",
                "__strategy.closed_trades",
            ),
        }
        if arr in _strat_hist:
            self.uses_strategy = True
            self.object_mode = True
            hist_arr, live = _strat_hist[arr]
            self.arrays.add(hist_arr)
            off = self._safe_history_offset(slice_val)
            # offset 0 → live (entries this bar update size before plots)
            return (
                f"({live} if ({off}) == 0 else "
                f"({hist_arr}[__bar_idx - ({off})] "
                f"if (({off}) >= 0 and __bar_idx >= ({off}) and "
                f"(__bar_idx - ({off})) < len({hist_arr})) else np.nan))"
            )

        # Per-bar numeric calls and arithmetic have no series of their own.
        # Store this bar, then read the offset: ``ta.lowest(src, len)[off]``
        # is that lowest from ``off`` bars ago. Literals stay in the fallback.
        # A UDF would share one buffer and advance incremental TA once per call.
        if (
            not self.in_function
            and not self._is_numeric_or_bool_literal(arr)
            and not arr.startswith(("'", '"', "{", "str("))
            and "'__type__'" not in arr
        ):
            buf = f"__hexpr{self._hist_expr_n}_arr"
            self._hist_expr_n += 1
            self.arrays.add(buf)
            off = self._safe_history_offset(slice_val)
            return f"numba_history_store({buf}, __bar_idx, ({arr}), {off})"

        # Strategy / broker scalars, call results, arithmetic, literals, …
        return self._scalar_history_fallback(arr, slice_val)

    def _switch_case_is_expr(self, case) -> bool:
        """True when a switch arm can live inside a Python ternary expression."""
        body = getattr(case, "body", None) or []
        if not body:
            return True
        for stmt in body:
            # ``upVol += volume`` must mutate declaration storage (series write
            # or Python local), not a walrus local that may be unbound.
            if isinstance(stmt, ast.AugAssign):
                return False
            if isinstance(stmt, (ast.Assign, ast.ReAssign)):
                if not isinstance(stmt.target, ast.Name):
                    return False
                continue
            if isinstance(stmt, ast.Expr):
                if isinstance(
                    stmt.value,
                    (ast.If, ast.ForTo, ast.ForIn, ast.While, ast.Switch),
                ):
                    return False
                continue
            if isinstance(stmt, (ast.If, ast.ForTo, ast.ForIn, ast.While, ast.Switch)):
                return False
            return False
        return True

    def _switch_assign_walrus(self, stmt) -> str | None:
        """``name := rhs`` for Assign/ReAssign/AugAssign of a simple Name."""
        if isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name):
            name = stmt.target.id
            if self.in_function:
                self.local_vars.add(name)
                self.ident_map.setdefault(name, self._safe_ident(name))
                py = self._py_ident(name)
            else:
                py = self._protect_module_shadow(name)
            # Expand a += x → (a := ((a) + (x)))
            op = stmt.op
            if isinstance(op, ast.Add):
                op_s = "+"
            elif isinstance(op, ast.Sub):
                op_s = "-"
            elif isinstance(op, ast.Mult):
                op_s = "*"
            elif isinstance(op, ast.Div):
                op_s = "/"
            elif isinstance(op, ast.Mod):
                op_s = "%"
            else:
                op_s = "+"
            rhs = self.visit(stmt.value)
            return f"({py} := (({py}) {op_s} ({rhs})))"
        if not isinstance(stmt, (ast.Assign, ast.ReAssign)):
            return None
        if not isinstance(stmt.target, ast.Name):
            return None
        name = stmt.target.id
        if self.in_function:
            self.local_vars.add(name)
            self.ident_map.setdefault(name, self._safe_ident(name))
            py = self._py_ident(name)
        else:
            py = self._protect_module_shadow(name)
        rhs = self.visit(stmt.value)
        return f"({py} := ({self._dmi_as_scalar(rhs)}))"

    def _switch_eq_expr(self, subject: str, subject_node, pat) -> str:
        """Pine ``==`` for a switch arm. ``na == na`` is true; strings stay ``==``."""
        pat_v = self.visit(pat)
        sub_str = self._is_stringy_value(subject_node) or self._looks_like_string_expr(subject)
        pat_str = self._is_stringy_value(pat) or self._looks_like_string_expr(pat_v)
        if sub_str or pat_str:
            return f"({subject}) == ({pat_v})"
        return f"numba_pine_eq({self._na_wrap_num(subject)}, {self._na_wrap_num(pat_v)})"

    def _switch_arm_cond(self, subject: str | None, pat, subject_node=None) -> str:
        """Equality / truth test for a switch arm, including multi-value tuples.

        Numeric arms use :func:`numba_pine_eq` so ``switch na`` matches the
        ``na`` arm (IEEE ``nan == nan`` is false). Boolean arms (no subject)
        go through :func:`pine_bool` so a NaN pattern is not truthy.
        """
        if isinstance(pat, ast.Tuple) and getattr(pat, "elts", None):
            if subject is not None:
                return "(" + " or ".join(self._switch_eq_expr(subject, subject_node, e) for e in pat.elts) + ")"
            return "(" + " or ".join(f"pine_bool({self.visit(e)})" for e in pat.elts) + ")"
        if subject is not None:
            return self._switch_eq_expr(subject, subject_node, pat)
        return f"pine_bool({self.visit(pat)})"

    def visit_Switch(self, node: ast.Switch):
        """Lower ``switch`` / ``switch subject``.

        Pure expression arms → nested ternary (value context).
        Assign/ReAssign arms use walrus so ``_S := x`` is expression-safe.
        AugAssign arms (``upVol += volume``) use the statement if/elif chain
        so they mutate the same storage as the declaration.
        Arms with if/for/side-effect blocks → if/elif statement chain.
        """
        subject_node = getattr(node, "subject", None)
        subject = self.visit(subject_node) if subject_node is not None else None
        cases = list(node.cases or [])
        pure = all(self._switch_case_is_expr(c) for c in cases)

        def _case_value_expr(case) -> str:
            body = getattr(case, "body", None) or []
            if not body:
                return "np.nan"
            if len(body) == 1:
                stmt = body[0]
                walrus = self._switch_assign_walrus(stmt)
                if walrus is not None:
                    return walrus
                if isinstance(stmt, ast.Expr):
                    val = self.visit(stmt.value)
                else:
                    val = self.visit(stmt)
                return val if val else "np.nan"
            # Multi-stmt arms need walrus binds — not nopython-safe.
            self.object_mode = True
            parts: list[str] = []
            for stmt in body[:-1]:
                walrus = self._switch_assign_walrus(stmt)
                if walrus is not None:
                    parts.append(walrus)
                    continue
                v = self.visit(stmt)
                if v:
                    parts.append(f"({v})")
            last_stmt = body[-1]
            walrus = self._switch_assign_walrus(last_stmt)
            if walrus is not None:
                last = walrus
            elif isinstance(last_stmt, ast.Expr):
                last = self.visit(last_stmt.value) or "np.nan"
            else:
                last = self.visit(last_stmt) or "np.nan"
            if not parts:
                return last
            parts.append(last)
            return f"({', '.join(parts)})[{len(parts) - 1}]"

        if pure:
            expr = "np.nan"
            for case in reversed(cases):
                case_val = _case_value_expr(case)
                pat = getattr(case, "pattern", None)
                if pat is None:
                    # Mid/last default becomes the else base. Later source
                    # defaults overwrite first here; first-in-source wins.
                    expr = case_val
                    continue
                cond = self._switch_arm_cond(subject, pat, subject_node)
                expr = f"({case_val} if {cond} else {expr})"
            return expr

        # Statement form for arms with nested if/for/etc.
        self.object_mode = True
        lines: list[str] = []
        first = True
        default_body = None
        seen_default = False
        for case in cases:
            pat = getattr(case, "pattern", None)
            body = getattr(case, "body", None) or []
            if pat is None:
                if default_body is None:
                    default_body = body
                seen_default = True
                continue
            if seen_default:
                continue
            cond = self._switch_arm_cond(subject, pat, subject_node)
            lines.append(f"if {cond}:" if first else f"elif {cond}:")
            first = False
            emitted = 0
            for stmt in body or []:
                val = self.visit(stmt)
                if val:
                    lines.append("    " + val.replace("\n", "\n    "))
                    emitted += 1
            if emitted == 0:
                lines.append("    pass")
        if default_body is not None:
            lines.append("else:")
            emitted = 0
            for stmt in default_body or []:
                val = self.visit(stmt)
                if val:
                    lines.append("    " + val.replace("\n", "\n    "))
                    emitted += 1
            if emitted == 0:
                lines.append("    pass")
        elif not lines:
            return "np.nan"
        return "\n".join(lines) if lines else "np.nan"

    def _pine_bool_expr(self, expr: str) -> str:
        """Wrap a condition so Pine ``na`` (NaN / None) is false.

        Python treats ``np.nan`` as true (``bool(np.nan) is True``, ``if np.nan``
        takes the body). :func:`pine_bool` maps NaN and ``None`` to false and
        is overloaded for nopython.
        """
        e = (expr or "").strip()
        if not e:
            return "False"
        if e in ("True", "False"):
            return e
        if e.startswith("pine_bool("):
            return e
        return f"pine_bool({e})"

    def _as_bool_cond(self, expr: str, *, node=None) -> str:
        """Coerce a condition so bare series arrays never hit Python truth tests.

        - Full series buffers (``foo_arr``, ``close_arr``) → current-bar value.
        - Every result goes through :meth:`_pine_bool_expr` (``na`` is false).
        - Defensive: ndarray truth is never taken (index the current bar).
        """
        e = (expr or "").strip()
        if not e:
            return "False"
        # Already a comparison / boolean op / unary not — still na-coerce below.
        if e.endswith("[__bar_idx]"):
            return self._pine_bool_expr(e)
        # Bare series array identifier
        if self._is_series_array_base(e) and not e.endswith("[__bar_idx]"):
            return self._pine_bool_expr(f"{e}[__bar_idx]")
        # Name that is a tracked series → index current bar
        if node is not None and isinstance(node, ast.Name):
            nid = node.id
            # UDF params/locals shadow script-level series of the same name
            # (``bool showMetrics = …`` then ``countRows(showMetrics) => if showMetrics``).
            if self.in_function and nid in self.local_vars:
                if nid in self.series_params:
                    return self._pine_bool_expr(f"{self._py_ident(nid)}[__bar_idx]")
                if nid in self.series_locals:
                    return self._pine_bool_expr(f"{self._py_ident(nid)}_arr[__bar_idx]")
                return self._pine_bool_expr(e)
            if f"{nid}_arr" in self.arrays or nid in self.string_series:
                return self._pine_bool_expr(f"{nid}_arr[__bar_idx]")
            if nid in self.series_params:
                return self._pine_bool_expr(f"{self._py_ident(nid)}[__bar_idx]")
            if nid in self.series_locals:
                return self._pine_bool_expr(f"{self._py_ident(nid)}_arr[__bar_idx]")
        # Identifier ending in _arr without index (free var / param mishap)
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*_arr", e):
            return self._pine_bool_expr(f"{e}[__bar_idx]")
        return self._pine_bool_expr(e)

    def _try_if_as_ternary(self, node: ast.If) -> str | None:
        """Emit a Python ternary when every branch is a single pure expression.

        Pine if-expressions used as RHS (``x = if cond\n    a\nelse\n    b``)
        must not become multi-line ``if`` statements embedded in
        ``safe_float(if ...)`` — that is invalid Python.

        Statement-like arms (``for`` / ``while`` / multi-line / empty) must
        fall through to statement-form ``visit_If`` so we never produce
        ``(i = 0\\nwhile … if cond else np.nan)``.
        """

        def _single_pure_expr(stmts) -> str | None:
            if not stmts or len(stmts) != 1:
                return None
            s = stmts[0]
            if isinstance(s, (ast.ForTo, ast.ForIn, ast.While, ast.Break, ast.Continue, ast.Once)):
                return None
            if isinstance(s, (ast.Assign, ast.ReAssign)):
                return None
            if isinstance(s, ast.If):
                return self._try_if_as_ternary(s)
            if isinstance(s, ast.Expr):
                if isinstance(s.value, ast.If):
                    return self._try_if_as_ternary(s.value)
                if isinstance(s.value, (ast.ForTo, ast.ForIn, ast.While, ast.Switch, ast.Once)):
                    return None
                # Reject statement-like nested forms; plain exprs only.
                val = self.visit(s.value)
                if not val or not str(val).strip():
                    return None
                stripped = str(val).lstrip()
                if "\n" in val or stripped.startswith(("if ", "for ", "while ", "else:", "elif ", "return ", "raise ")):
                    return None
                return val
            return None

        body = _single_pure_expr(node.body)
        if body is None:
            return None
        if node.orelse:
            else_e = _single_pure_expr(node.orelse)
            if else_e is None:
                return None
        else:
            else_e = "np.nan"
        test = self._as_bool_cond(self.visit(node.test), node=node.test)
        return f"({body} if {test} else {else_e})"

    def _coerce_if_assign_val(self, target_store: str, val: str) -> str:
        """Coerce if-branch values written into float64 series targets."""
        if not target_store.endswith("[__bar_idx]"):
            return val
        base = target_store[: -len("[__bar_idx]")]
        name = base[: -len("_arr")] if base.endswith("_arr") else base
        # Object / string series accept any Python value
        if name in self.string_series or name in self.udt_vars:
            return val
        if self._is_safe_numeric_expr(val):
            return val
        self.object_mode = True
        if val.startswith("safe_float("):
            return val
        return f"safe_float({val})"

    def _emit_if_assign(self, target_store: str, node: ast.If) -> str:
        """Emit multi-branch if that assigns ``target_store = <tail expr>`` per arm.

        Used for Pine if-expressions with mid-branch side effects
        (``x = if c\n    a := 1\n    true\nelse\n    false``).
        """
        test = self._as_bool_cond(self.visit(node.test), node=node.test)
        lines = [f"if {test}:"]

        def _emit_branch(stmts) -> list[str]:
            out: list[str] = []
            if not stmts:
                out.append(f"    {target_store} = np.nan")
                return out
            for i, stmt in enumerate(stmts):
                is_tail = i == len(stmts) - 1
                if is_tail and isinstance(stmt, ast.If):
                    # elif chain: nested if-assign
                    nested = self._emit_if_assign(target_store, stmt)
                    out.append("    " + nested.replace("\n", "\n    "))
                    continue
                if is_tail and isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.If):
                    nested = self._emit_if_assign(target_store, stmt.value)
                    out.append("    " + nested.replace("\n", "\n    "))
                    continue
                if is_tail and isinstance(stmt, ast.Expr):
                    val = self._coerce_if_assign_val(target_store, self.visit(stmt.value))
                    out.append(f"    {target_store} = {val}")
                    continue
                if is_tail and isinstance(stmt, (ast.Assign, ast.ReAssign)):
                    # assign then store the assigned name/value
                    line = self.visit(stmt)
                    if line:
                        out.append("    " + line.replace("\n", "\n    "))
                    # Prefer reading back LHS for series/scalars
                    if isinstance(stmt.target, ast.Name):
                        lhs = self.visit(ast.Name(id=stmt.target.id, ctx=ast.Load()))
                        lhs = self._coerce_if_assign_val(target_store, lhs)
                        out.append(f"    {target_store} = {lhs}")
                    else:
                        out.append(f"    {target_store} = np.nan")
                    continue
                # mid-branch statement (side effect)
                line = self.visit(stmt)
                if line:
                    out.append("    " + line.replace("\n", "\n    "))
            if not any(target_store in ln for ln in out):
                out.append(f"    {target_store} = np.nan")
            return out

        lines.extend(_emit_branch(node.body))
        if node.orelse:
            lines.append("else:")
            lines.extend(_emit_branch(node.orelse))
        else:
            lines.append("else:")
            lines.append(f"    {target_store} = np.nan")
        return "\n".join(lines)

    def _emit_switch_assign(self, target_store: str, node: ast.Switch) -> str:
        """Statement-form switch that writes ``target_store = <arm tail>``."""
        subject_node = getattr(node, "subject", None)
        subject = self.visit(subject_node) if subject_node is not None else None
        cases = list(node.cases or [])
        self.object_mode = True
        lines: list[str] = []
        first = True
        default_body = None
        seen_default = False

        def _emit_arm(body) -> list[str]:
            out: list[str] = []
            stmts = list(body or [])
            if not stmts:
                out.append(f"    {target_store} = np.nan")
                return out
            for i, stmt in enumerate(stmts):
                is_tail = i == len(stmts) - 1
                if is_tail and isinstance(stmt, ast.If):
                    nested = self._emit_if_assign(target_store, stmt)
                    out.append("    " + nested.replace("\n", "\n    "))
                    continue
                if is_tail and isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.If):
                    nested = self._emit_if_assign(target_store, stmt.value)
                    out.append("    " + nested.replace("\n", "\n    "))
                    continue
                if is_tail and isinstance(stmt, ast.Expr):
                    val = self._coerce_if_assign_val(target_store, self.visit(stmt.value))
                    out.append(f"    {target_store} = {val}")
                    continue
                line = self.visit(stmt)
                if line:
                    out.append("    " + line.replace("\n", "\n    "))
            if not any(target_store in ln for ln in out):
                out.append(f"    {target_store} = np.nan")
            return out

        for case in cases:
            pat = getattr(case, "pattern", None)
            body = getattr(case, "body", None) or []
            if pat is None:
                if default_body is None:
                    default_body = body
                seen_default = True
                continue
            if seen_default:
                continue
            cond = self._switch_arm_cond(subject, pat, subject_node)
            lines.append(f"if {cond}:" if first else f"elif {cond}:")
            first = False
            lines.extend(_emit_arm(body))
        if default_body is not None:
            lines.append("else:")
            lines.extend(_emit_arm(default_body))
        elif not lines:
            return f"{target_store} = np.nan"
        else:
            lines.append("else:")
            lines.append(f"    {target_store} = np.nan")
        return "\n".join(lines)

    def visit_If(self, node: ast.If):
        # Expression-context pure if → ternary (avoids ``safe_float(if …)``).
        if not self.if_return_mode:
            tern = self._try_if_as_ternary(node)
            if tern is not None:
                return tern
        test = self._as_bool_cond(self.visit(node.test), node=node.test)
        lines = [f"if {test}:"]
        ret_mode = self.if_return_mode

        def _emit_branch(stmts) -> list[str]:
            out: list[str] = []
            for i, stmt in enumerate(stmts):
                is_tail = i == len(stmts) - 1
                prev = self.if_return_mode
                # Keep return-mode only for tail nested if / if-expr
                if (
                    ret_mode
                    and is_tail
                    and (isinstance(stmt, ast.If) or (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.If)))
                ):
                    self.if_return_mode = True
                    target = stmt.value if isinstance(stmt, ast.Expr) else stmt
                    val = self.visit(target)
                else:
                    self.if_return_mode = False
                    val = self.visit(stmt)
                    if ret_mode and is_tail and val and isinstance(stmt, ast.Expr):
                        # Never return-wrap statements: for/while (Expr-wrapped),
                        # multi-line blocks, bare assigns, statement-form switch.
                        inner = stmt.value
                        stripped = val.lstrip()
                        first_phys = stripped.split("\n", 1)[0]
                        is_stmt_like = (
                            isinstance(
                                inner,
                                (ast.ForTo, ast.ForIn, ast.While, ast.If, ast.Switch, ast.Once),
                            )
                            or "\n" in val
                            or stripped.startswith(
                                (
                                    "if ",
                                    "for ",
                                    "while ",
                                    "once ",
                                    "return ",
                                    "else:",
                                    "elif ",
                                    "raise ",
                                )
                            )
                            or bool(
                                re.match(
                                    r"^[A-Za-z_][\w\.]*(\[[^\]]*\])?\s*=(?!=)",
                                    first_phys,
                                )
                            )
                        )
                        if not is_stmt_like:
                            val = f"return {val}"
                self.if_return_mode = prev
                if val:
                    val = val.replace("\n", "\n    ")
                    out.append(f"    {val}")
            if not out:
                out.append("    return np.nan" if ret_mode else "    pass")
            elif ret_mode and not any("return " in ln for ln in out):
                # Only append trailing return for pure-value ifs; statement-only
                # arms (for-loops) must not force a fake return np.nan after them
                # when the branch already ran as a statement.
                if not any(
                    ln.lstrip().startswith(("for ", "while ", "if ", "_i ", "__step")) or "\n" in ln for ln in out
                ):
                    out.append("    return np.nan")
            return out

        lines.extend(_emit_branch(node.body))
        if node.orelse:
            lines.append("else:")
            lines.extend(_emit_branch(node.orelse))
        elif ret_mode:
            lines.append("else:")
            lines.append("    return np.nan")
        return "\n".join(lines)

    def visit_Once(self, node: ast.Once):
        """Lower ``once [cond]`` to a persistent fired flag + nested if.

        The fired flag latches only when ``__isconfirmed`` (historical bars and
        the last tick of a realtime bar). Unconfirmed intermediate ticks may
        re-run the body; snapshot/restore also rolls the flag back.
        """
        flag = self._alloc_once_flag()
        test = "True" if node.test is None else self._as_bool_cond(self.visit(node.test), node=node.test)
        lines = [f"if not {flag}:", f"    if {test}:"]
        n = 0
        for stmt in node.body or []:
            val = self.visit(stmt)
            if val:
                val = val.replace("\n", "\n        ")
                lines.append(f"        {val}")
                n += 1
        if n == 0:
            lines.append("        pass")
        lines.append("        if __isconfirmed:")
        lines.append(f"            {flag} = True")
        return "\n".join(lines)

    def visit_FunctionDef(self, node: ast.FunctionDef):
        """Emit a module-scope UDF with series/state/context packing.

        Analysis passes (in order):

        1. Collect assigned locals + history subscript bases.
        2. Mark series params (history / TA consumers) and series locals
           (persistent ``__st_{fn}_{local}`` across bars).
        3. Body gen with :attr:`ident_map` (keyword/builtin shadows, UDF name
           collisions → ``__p`` / ``__loc`` suffixes).
        4. Free scalars/series from outer script (UDFs cannot close over the
           bar-loop frame under njit) plus transitive callee free vars.
        5. Trailing params: drawings, ``n_bars``, chart OHLCV + ``__bar_idx``,
           ``__strategy`` when referenced.

        Call sites must match param order via :meth:`_emit_user_func_call`.
        Numeric mode prefixes ``@numba.njit(cache=False)``; object mode omits it.
        """
        # Pine name (may be a Python keyword like ``from``) + safe def name
        pine_name = node.name
        func_name = self._safe_ident(pine_name)
        if func_name != pine_name:
            self.func_name_map[pine_name] = func_name
        args = [arg.name for arg in node.args if hasattr(arg, "name")]
        arg_set = set(args)
        n_formals = len(args)
        recv_type = None
        if node.args:
            recv_type = self._type_spec_name(getattr(node.args[0], "type", None))
        # Same-name overloads (free func + method): unique py name per def.
        # Do not clobber the first overload's metadata under the Pine id.
        is_overload = pine_name in self.user_funcs
        if is_overload:
            prev_list = self.func_overloads.get(pine_name, [])
            if prev_list:
                prev_py = prev_list[-1]
                prev_n = len(self.func_param_names.get(prev_py, []))
                self.func_name_map.setdefault(f"{pine_name}__{prev_n}", prev_py)
            func_name = self._safe_ident(f"{pine_name}__{n_formals}")
            if func_name in self.user_funcs or func_name in self.func_param_names:
                suffix = recv_type or "ov"
                func_name = self._safe_ident(f"{pine_name}__{n_formals}_{suffix}")
                n = 2
                while func_name in self.user_funcs or func_name in self.func_param_names:
                    func_name = self._safe_ident(f"{pine_name}__{n_formals}_{suffix}{n}")
                    n += 1
            self.func_name_map[f"{pine_name}__{n_formals}"] = func_name
            if recv_type:
                self.func_name_map[f"{pine_name}__{n_formals}__{recv_type}"] = func_name
        # Register under both Pine and safe names so call lookup works either way
        self.user_funcs.add(pine_name)
        self.user_funcs.add(func_name)
        ov_list = self.func_overloads.setdefault(pine_name, [])
        if func_name not in ov_list:
            ov_list.append(func_name)
        self.func_receiver_types[func_name] = recv_type
        self.func_param_type_tags[func_name] = [
            self._type_spec_name(getattr(a, "type", None)) for a in node.args if hasattr(a, "name")
        ]
        if recv_type:
            self.func_name_map.setdefault(f"{pine_name}__{n_formals}__{recv_type}", func_name)
        typed_param_restore: list[tuple[str, str | None, bool]] = []
        for arg in node.args:
            if not hasattr(arg, "name"):
                continue
            ty = self._type_spec_name(getattr(arg, "type", None))
            if not ty:
                continue
            had = arg.name in self.udt_var_types
            typed_param_restore.append((arg.name, self.udt_var_types.get(arg.name), had))
            self.udt_var_types[arg.name] = ty

        def _bind_func_meta(mapping, value) -> None:
            mapping[func_name] = value
            if not is_overload:
                mapping[pine_name] = value

        # Early formal list so recursive/body method-form checks see arity
        # (full free-scalar / series metadata is still filled after body gen).
        _bind_func_meta(self.func_param_names, list(args))
        self.func_param_names[f"{pine_name}__{n_formals}"] = list(args)
        self.func_name_map.setdefault(f"{pine_name}__{n_formals}", func_name)
        if getattr(node, "export", None) or getattr(node, "method", None):
            # export / method in libraries → always object mode
            self.object_mode = True
        # Save full parent scope so nested UDF defs (docs-invalid, but present in
        # corpus demos) do not clobber the enclosing function's locals/params.
        prev_in_function = self.in_function
        prev_series = set(self.series_params)
        prev_series_locals = set(self.series_locals)
        prev_param_names = set(self.param_names)
        prev_ident = dict(self.ident_map)
        prev_local_vars = set(self.local_vars)
        prev_numeric_locals = set(self.numeric_locals)
        prev_history = set(getattr(self, "history_names_current", set()))
        prev_free_scalars = set(getattr(self, "_free_scalars_current", set()))
        prev_func_name = getattr(self, "_current_func_name", None)
        prev_local_seq = set(getattr(self, "local_sequence_vars", set()))
        prev_if_return = bool(getattr(self, "if_return_mode", False))
        prev_var_locals = set(getattr(self, "var_locals", set()))
        self.in_function = True
        # Metadata keys use Pine name (call sites resolve via Pine id / attr)
        self._current_func_name = pine_name
        self.local_vars = set(args)
        self.numeric_locals = set()
        self.local_sequence_vars = set()
        self.if_return_mode = False
        # Capture optional param defaults for call-site fill
        defaults_map: dict[str, str] = {}
        for arg in node.args:
            if not hasattr(arg, "name"):
                continue
            d = getattr(arg, "default", None)
            if d is not None:
                defaults_map[arg.name] = self.visit(d)
        _bind_func_meta(self.func_param_defaults, defaults_map)
        self.func_param_defaults[f"{pine_name}__{n_formals}"] = defaults_map
        self.param_names = set(args)
        # Rename params that shadow Python builtins (len, sum, id, …)
        # Also params that shadow a *different* UDF (``model`` param vs ``export model``)
        # so ``model(1)`` still calls the function while the param is ``model__p``.
        self.ident_map = {}
        for a in args:
            if a in self._MODULE_SHADOW_IDENTS:
                self.ident_map[a] = f"{a}__loc"
            elif a in self.user_funcs and a not in (pine_name, func_name):
                self.ident_map[a] = f"{self._safe_ident(a)}__p"
            else:
                self.ident_map[a] = self._safe_ident(a)

        # Pass 0: assigned locals + names used under history subscript + var locals
        assigned: set[str] = set()
        history_names: set[str] = set()
        var_names: set[str] = set()
        for stmt in node.body:
            self._collect_assigned_names(stmt, assigned)
            self._collect_history_names(stmt, history_names)
            self._collect_var_names(stmt, var_names)
        self.history_names_current = set(history_names)
        self.var_locals = {n for n in var_names if n in assigned and n not in arg_set and n not in self.loop_counters}

        # Safe names for assigned locals (sum, max, min, …).
        # Also rename locals that shadow a UDF (``mama = mama(...)`` → UnboundLocal).
        for n in assigned:
            if n in self._MODULE_SHADOW_IDENTS:
                self.ident_map[n] = f"{n}__loc"
            elif n in self._CHART_ARR_BASES and n not in arg_set:
                # ``var vol`` must not emit as ``vol_arr`` (chart volume formal)
                self.ident_map[n] = f"__user_{n}"
            elif n in self.user_funcs or n in {pine_name, func_name}:
                self.ident_map[n] = f"{self._safe_ident(n)}__loc"
            else:
                self.ident_map[n] = self._safe_ident(n)

        # Params used with history → series_params (full arrays from caller)
        self.series_params = set()
        for stmt in node.body:
            self._mark_series_params(stmt)
        # Only param names from this function count as series_params for body gen
        # (never promote loop counters / non-params via history_names alone)
        series_for_func = {a for a in args if a in self.series_params or a in history_names}
        # Body gen sees only this function's series params (avoid cross-fn name clash)
        self.series_params = set(series_for_func)

        # Assigned non-params used with history OR declared ``var`` → series_locals
        # (persistent ``__st_{fn}_{local}`` across bars). ``var`` inside a UDF must
        # survive bar-to-bar calls (auto_fib pivot arrays / line handles).
        # Exclude names that are only loop counters (not true series state)
        series_locals = sorted(
            n
            for n in (history_names | self.var_locals)
            if n in assigned and n not in arg_set and n not in self.loop_counters
        )
        self.series_locals = set(series_locals)
        self.local_vars |= assigned
        self._free_scalars_current = set()

        body_lines = []
        last_ast = node.body[-1] if node.body else None
        obj_before_body = self.object_mode
        # Pine if-expression as function result: emit returns on branches
        last_is_if_expr = isinstance(last_ast, ast.Expr) and isinstance(getattr(last_ast, "value", None), ast.If)
        last_is_if_stmt = isinstance(last_ast, ast.If)
        for i, stmt in enumerate(node.body):
            is_last = i == len(node.body) - 1
            if is_last and (last_is_if_expr or last_is_if_stmt):
                self.if_return_mode = True
                try:
                    if last_is_if_expr:
                        val = self.visit(stmt.value)
                    else:
                        val = self.visit(stmt)
                finally:
                    self.if_return_mode = False
            else:
                val = self.visit(stmt)
            if val:
                body_lines.append(val)

        # Keep free scalars even when they shadow a built-in namespace name
        # (``var matrix = matrix.new...`` then UDF uses ``matrix`` as the handle).
        free_scalars_set = {
            n
            for n in self._free_scalars_current
            if n not in arg_set
            and n not in assigned
            and n not in self.user_funcs
            and n not in self.loop_counters
            and n not in self.import_aliases
            and (
                n in self.scalar_vars
                or n in self.map_vars
                or (n not in _NS and n not in _COLOR_NAMES and n not in _ENUM_NS)
            )
        }
        # Transitive free scalars from nested UDF callees (e.g. suite helpers
        # calling ``_it`` need ``_private_suites`` even if not named in body text).
        body_text_for_free = "\n".join(body_lines)
        for callee, scs in getattr(self, "func_free_scalars", {}).items():
            if callee in (pine_name, func_name):
                continue
            # only if body actually calls that callee
            if not re.search(rf"\b{re.escape(callee)}\s*\(", body_text_for_free):
                # also check py-mapped name
                py_cal = self.func_name_map.get(callee, callee)
                if not re.search(rf"\b{re.escape(py_cal)}\s*\(", body_text_for_free):
                    continue
            for sc in scs:
                if (
                    sc not in arg_set
                    and sc not in assigned
                    and sc not in self.user_funcs
                    and sc not in self.loop_counters
                    and sc not in free_scalars_set
                ):
                    free_scalars_set.add(sc)
        free_scalars = sorted(free_scalars_set)
        # Keyed by emitted py name (and Pine id for the first overload) so
        # ``_emit_user_func_call`` can resolve extras after overload remap.
        _bind_func_meta(self.func_free_scalars, free_scalars)
        if (
            self._func_body_returns_sequence(node, last_ast, body_lines)
            if hasattr(self, "_func_body_returns_sequence")
            else False
        ):
            self.func_returns_sequence.add(pine_name)
            self.func_returns_sequence.add(func_name)
        last_ret = self._func_last_value_expr(last_ast)
        if isinstance(last_ret, ast.Tuple) and not self._ast_expr_is_sequence(last_ret):
            # Numeric/mixed tuple return: ``a = f()`` is a handle; ``[p, q] = f()``
            # still unpacks into float series (see _visit_tuple_assign).
            # A UDT or string element is remembered so that unpack keeps the value.
            self.func_returns_tuple.add(pine_name)
            self.func_returns_tuple.add(func_name)
            self.func_returns_sequence.add(pine_name)
            self.func_returns_sequence.add(func_name)
            kinds = tuple(self._tuple_elem_kind(el) for el in last_ret.elts)
            if any(k != "num" for k in kinds):
                self.func_tuple_kinds[pine_name] = kinds
                self.func_tuple_kinds[func_name] = kinds
        if self._func_body_returns_udt(last_ast):
            self.func_returns_udt.add(pine_name)
            self.func_returns_udt.add(func_name)
            ret_type = self._infer_udt_type(self._func_last_value_expr(last_ast))
            if ret_type:
                # Key by the emitted function name only. Same-name overloads can
                # return different types; keying by the Pine name would let a
                # UDT overload poison a non-UDT call (pick(float) vs pick(int)).
                self.func_return_udt_types.setdefault(func_name, set()).add(ret_type)
            self.object_mode = True
        # Detect string/size-enum returning UDFs (``f_gTS → size.tiny``)
        if not hasattr(self, "func_returns_string"):
            self.func_returns_string: set[str] = set()
        if self._func_body_returns_string(body_lines):
            self.func_returns_string.add(func_name)
            # Mixed same-arity overloads: keep the Pine id numeric if an earlier
            # impl was (``negate(float)`` vs ``negate(color)``).
            if pine_name not in self.func_returns_numeric:
                self.func_returns_string.add(pine_name)
        # Proven-numeric UDFs (arith / numba_* / np.*) may stay in nopython
        # at assign/plot call sites. Fail closed if the body forced object mode.
        body_forced_object = self.object_mode and not obj_before_body
        if (
            not body_forced_object
            and pine_name not in self.func_returns_sequence
            and pine_name not in self.func_returns_string
            and pine_name not in getattr(self, "func_returns_udt", set())
        ):
            self.func_returns_numeric.add(pine_name)
            self.func_returns_numeric.add(func_name)
        # Record series metadata for call-site lowering (keep parent scope intact
        # until the end of this method — nested defs must not leave in_function=False).
        _bind_func_meta(self.func_series_params, series_for_func)
        _bind_func_meta(self.func_series_locals, list(series_locals))
        _bind_func_meta(self.func_param_names, list(args))
        # Temporarily expose this fn's series_params for free_series / needs_ctx
        # analysis below; restored (with optional accumulate) at function end.
        self.series_params = set(series_for_func)
        self.series_locals = set(series_locals)
        self.param_names = set(args)

        # njit forbids free vars: if body indexes chart series or uses __bar_idx
        # (series history, close/high/…, bar_index, or nested UDF that needs ctx),
        # inject full chart context as trailing params.
        body_text = "\n".join(body_lines)
        _ctx_tokens = (
            "__bar_idx",
            "open_arr",
            "high_arr",
            "low_arr",
            "close_arr",
            "vol_arr",
            "time_arr",
            *self._BARSTATE_CTX,
        )
        # Nested callees may need __st_* state arrays passed through this frame
        st_refs = sorted(set(re.findall(r"__st_[A-Za-z_][A-Za-z0-9_]*", body_text)))
        _bind_func_meta(self.func_st_params, st_refs)

        # series-local params: mangle chart OHLCV collisions (``var vol`` →
        # ``__user_vol_arr`` so chart ``vol_arr`` remains a distinct formal)
        sl_params = [self._series_local_arr(s) for s in series_locals]
        # Free script-level series referenced inside the UDF (e.g. hma3 uses outer `lag`)
        # Functions are emitted at module scope, so they cannot close over execute_script locals.
        _chart = {
            "open_arr",
            "high_arr",
            "low_arr",
            "close_arr",
            "vol_arr",
            "time_arr",
        }
        _scalar_arrs = {f"{n}_arr" for n in (self.scalar_vars | self.map_vars | self.loop_counters)}
        # Param py names (formals may already be named ``x_arr`` / ``src_arr``)
        _param_py = {self._py_ident(a) for a in args}
        free_series = sorted(
            {
                m
                for m in re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*_arr)\b", body_text)
                if m not in _chart
                and m not in sl_params
                and m not in _scalar_arrs
                and not m.startswith("__st_")
                # Drop this fn's series-param array form (``src_arr``) so we do
                # not double-pass it. Keep ``a_arr`` when ``a`` is a *simple*
                # param: nested callees still close over script-level ``a``.
                and m not in {f"{self._py_ident(a)}_arr" for a in args if a in series_for_func}
                # Never re-inject a formal (even when already named ``*_arr``)
                and m not in _param_py
                and m not in {self._py_ident(a) for a in args if a in series_for_func}
                # Drop fake series for bare locals assigned inside the UDF
                and m[: -len("_arr")] not in assigned
            }
            | {
                # Incremental TA state buffers (__ema0_st, __atr0_st, …)
                # plus call-site clones (__rma0_st_c1) used by nested UDF calls.
                m
                for m in re.findall(r"\b(__[A-Za-z][A-Za-z0-9_]*_st(?:_c\d+)*)\b", body_text)
                if m not in sl_params
            }
        )
        # Also bare series-param style names already covered; store for call site
        if not hasattr(self, "func_free_series"):
            self.func_free_series: dict[str, list[str]] = {}
        _bind_func_meta(self.func_free_series, free_series)
        # Ensure free series arrays are allocated in execute_script_compiled
        # (skip __*_st — those are sized by _alloc_fixed_state, not n_bars)
        for fs in free_series:
            if fs.endswith("_st") and fs.startswith("__"):
                continue
            # Host columns are execute_script_compiled params, never locals.
            if fs in _HOST_COLUMN_ARRS:
                continue
            self.arrays.add(fs)

        # Free runtime context: drawings surface + bar count (not chart OHLC).
        # UDFs are module-scope; they cannot close over execute_script locals.
        needs_drawings = "__drawings" in body_text
        needs_n_bars = bool(re.search(r"\bn_bars\b", body_text))
        _bind_func_meta(self.func_needs_drawings, needs_drawings)
        _bind_func_meta(self.func_needs_n_bars, needs_n_bars)
        if needs_drawings:
            self.object_mode = True

        needs_ctx = (
            any(tok in body_text for tok in _ctx_tokens)
            or bool(series_for_func)
            or bool(series_locals)
            or bool(st_refs)
            or bool(free_series)
            or bool(free_scalars)
        )
        # Emit safe Python param names for user-facing args.
        # Never put ``=default`` on the def when trailing required params
        # (series state / chart context) would follow — invalid Python.
        # Defaults are still applied at call sites via func_param_defaults.
        # Order must match _emit_user_func_call:
        #   args, sl, st, free_scalars, free_series, [__drawings], [n_bars],
        #   [chart...], [__strategy]
        param_list = []
        for a in args:
            param_list.append(self._py_ident(a))
        for p in sl_params:
            if p not in param_list:
                param_list.append(p)
        for p in st_refs:
            if p not in param_list:
                param_list.append(p)
        for p in free_scalars:
            py = self._py_ident(p)
            if py not in param_list:
                param_list.append(py)
        for p in free_series:
            if p not in param_list:
                param_list.append(p)
        if needs_drawings and "__drawings" not in param_list:
            param_list.append("__drawings")
        if needs_n_bars and "n_bars" not in param_list:
            param_list.append("n_bars")
        if needs_ctx:
            extra = [
                "open_arr",
                "high_arr",
                "low_arr",
                "close_arr",
                "vol_arr",
                "time_arr",
                "__bar_idx",
                *self._BARSTATE_CTX,
            ]
            param_list.extend(e for e in extra if e not in param_list)
            _bind_func_meta(self.func_needs_bar, True)
        else:
            _bind_func_meta(self.func_needs_bar, False)
        # ``data_feed`` / ``data_provider`` are execute_script_compiled locals;
        # UDFs are module-scope so they cannot close over them. A UDF needs them
        # as trailing params when it emits a security call directly or when its
        # body text already mentions them (transitive callee plumbing). Defaults
        # keep call sites that don't forward them working (feed unwired → None).
        needs_df = (
            self.func_needs_data_feed.get(pine_name)
            or self.func_needs_data_feed.get(func_name)
            or "data_feed" in body_text
            or "data_provider" in body_text
        )
        if needs_df:
            if not self.object_mode:
                # A feed handle is not a numba type — stay out of nopython.
                self.object_mode = True
            for e in ("data_feed", "data_provider"):
                if e not in param_list:
                    param_list.append(f"{e}=None")
        needs_strategy = "__strategy" in body_text
        if needs_strategy:
            self.object_mode = True
            self.uses_strategy = True
            if "__strategy" not in param_list:
                param_list = [*list(param_list), "__strategy"]
        _bind_func_meta(self.func_needs_strategy, needs_strategy)

        deco = "@numba.njit(cache=False)" if not self.object_mode else ""
        lines = []
        if deco:
            lines.append(deco)
        # Safe Python identifier (``from`` → ``from_``); call sites use func_name_map
        lines.append(f"def {func_name}({', '.join(param_list)}):")
        if not body_lines:
            lines.append("    pass")
        else:
            # Only wrap a pure expression result — never `if`/`for`/`while` as `return if …`
            # (if-expr results already contain return statements via if_return_mode)
            # Also return the value of a final Assign/ReAssign (Pine `out := expr` UDFs).
            last_is_assign = isinstance(last_ast, (ast.Assign, ast.ReAssign))
            last_val = getattr(last_ast, "value", None) if isinstance(last_ast, ast.Expr) else None
            last_is_ctrl = isinstance(last_val, (ast.If, ast.ForTo, ast.While, ast.ForIn)) or isinstance(
                last_ast, (ast.ForTo, ast.ForIn, ast.While)
            )
            returnable = (isinstance(last_ast, ast.Expr) and not last_is_ctrl and not last_is_if_expr) or last_is_assign
            # Pine ``for … in …`` / ``for i = a to b`` as last stmt: last body
            # expr is the loop value (e.g. ``for x in arr\n    result`` or
            # factorial ``for i = 1 to n\n    r := r * i\n    r``).
            last_is_for = isinstance(last_ast, (ast.ForIn, ast.ForTo)) or isinstance(last_val, (ast.ForIn, ast.ForTo))
            for_ret_name: str | None = None
            if last_is_for and body_lines:
                # Find trailing bare name expression inside the for block only
                # (``for x in arr\n    result`` → return result). Do NOT fall back
                # to arbitrary assigned locals (``zone_color = …`` mid-loop is not
                # the function result and may be unbound).
                # ForTo emission appends ``i += __step_i`` after the body — skip
                # that auto-increment so ``r`` (the Pine result) is still found.
                last_line = body_lines[-1]
                phys_lines = [ln.strip() for ln in last_line.split("\n") if ln.strip()]
                _step_inc = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*\+=\s*__step_[A-Za-z_][A-Za-z0-9_]*$")
                for tail in reversed(phys_lines):
                    if _step_inc.match(tail):
                        continue
                    m_tail = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)", tail)
                    if m_tail:
                        for_ret_name = m_tail.group(1)
                    break
            for i, raw_line in enumerate(body_lines):
                is_last = i == len(body_lines) - 1
                line = raw_line.replace("\n", "\n    ")
                stripped = line.lstrip()
                # Detect real assignment statements only — never treat kwargs in a
                # call (``__strategy.close(id=..., qty=...)``) as assignment. A
                # previous ``=``-anywhere regex produced truncated returns like
                # ``return __strategy.close(id``.
                first_phys = stripped.split("\n", 1)[0]
                looks_assign = last_is_assign or bool(
                    re.match(
                        r"^[A-Za-z_][\w\.]*(\[[^\]]*\])?\s*=(?!=)",
                        first_phys,
                    )
                )
                # Multi-line statement blocks (statement-form switch → if/elif)
                # must not become ``return if …``.
                looks_stmt_block = "\n" in stripped or stripped.startswith(
                    ("if ", "for ", "while ", "else:", "elif ", "try:", "with ", "return ")
                )
                if is_last and returnable and not looks_assign and not looks_stmt_block:
                    lines.append(f"    return {line}")
                else:
                    lines.append(f"    {line}")
                    if is_last and returnable and looks_assign:
                        # Pine UDF ending in `out := expr` should return that value
                        # (e.g. custom _rma). Prefer LHS read-back over np.nan.
                        # Never split on the first '=' — walrus inside udt_set_field
                        # (``__u := (self)``) truncated to ``return udt_set_field(..., __u :``.
                        m_lhs = re.match(
                            r"^([A-Za-z_][\w\.]*(\[[^\]]*\])?)\s*=(?!=)",
                            first_phys,
                        )
                        if m_lhs:
                            lines.append(f"    return {m_lhs.group(1)}")
                        elif first_phys.startswith(("if ", "for ", "while ")):
                            lines.append("    return np.nan")
                        elif first_phys.startswith("udt_set_field"):
                            # Already emitted as a statement; do not call again
                            # (would double-apply ``self.total := self.total + v``).
                            if lines and lines[-1].lstrip() == first_phys:
                                lines[-1] = f"    __ret = {first_phys}"
                            else:
                                lines.append(f"    __ret = {first_phys}")
                            lines.append("    return __ret")
                        else:
                            lines.append(f"    return {first_phys}")
                    elif is_last and last_is_for and for_ret_name:
                        lines.append(f"    return {for_ret_name}")
        self.functions.append("\n".join(lines))
        for pname, old_ty, had_ty in typed_param_restore:
            if had_ty:
                self.udt_var_types[pname] = old_ty
            else:
                self.udt_var_types.pop(pname, None)
        # Restore parent UDF scope (critical for nested FunctionDef demos)
        self.in_function = prev_in_function
        self._current_func_name = prev_func_name
        self.local_vars = prev_local_vars
        # Top-level: accumulate series_params for later call-site lowering;
        # nested: pure restore so outer UDF body still sees its own params.
        if prev_in_function:
            self.series_params = prev_series
            self.series_locals = prev_series_locals
        else:
            self.series_params = prev_series | series_for_func
            self.series_locals = prev_series_locals
        self.param_names = prev_param_names
        self.ident_map = prev_ident
        self.numeric_locals = prev_numeric_locals
        self.history_names_current = prev_history
        self._free_scalars_current = prev_free_scalars
        self.local_sequence_vars = prev_local_seq
        self.if_return_mode = prev_if_return
        self.var_locals = prev_var_locals
        return ""

    def _infer_udt_type(self, node) -> str | None:
        """UDT type id from ``Type.new()``, ``Type.new().init()``, or a typed var."""
        if node is None:
            return None
        if isinstance(node, ast.Name):
            if node.id in self.udt_types:
                return node.id
            return getattr(self, "udt_var_types", {}).get(node.id)
        if isinstance(node, ast.Attribute):
            if node.attr == "new":
                resolved = self._library_type_name(node.value)
                if resolved:
                    return resolved
            # Chained ctor helpers only — not ``obj.update()`` / arbitrary methods
            if node.attr in ("init", "copy", "new"):
                return self._infer_udt_type(node.value)
            return None
        if isinstance(node, ast.Call):
            return self._infer_udt_type(node.func)
        return None

    def _note_udt_var(self, name: str, type_name: str | None = None) -> None:
        self.udt_vars.add(name)
        if type_name:
            self.udt_var_types[name] = type_name

    def _udf_formal_count(self, name: str) -> int:
        """Number of user formals for a UDF (0 if unknown / not yet registered)."""
        ovs = getattr(self, "func_overloads", {}).get(name)
        if ovs:
            best = 0
            for py in ovs:
                params = self.func_param_names.get(py)
                if params is not None:
                    best = max(best, len(params))
            if best:
                return best
        params = self.func_param_names.get(name)
        if params is not None:
            return len(params)
        # Currently emitting this function: use live param_names
        if name == getattr(self, "_current_func_name", None):
            return len(getattr(self, "param_names", set()) or [])
        return 0

    # TA / math helpers whose first arg is a series source (when present).
    # 1-arg forms of highest/lowest/etc. take a period, not a source — see below.
    _SERIES_SRC_ALWAYS: frozenset[str] = frozenset(
        {
            "sma",
            "ema",
            "rma",
            "wma",
            "rsi",
            "stdev",
            "change",
            "bb",
            "macd",
            "linreg",
            "rci",
            "cci",
            "vwap",
            "cum",
            "percentile_nearest_rank",
            "valuewhen",
            "stoch",
            "barssince",
            "pivothigh",
            "pivotlow",
            "ta_sma",
            "ta_ema",
            "ta_rma",
            "ta_wma",
            "ta_rsi",
            "ta_stdev",
            "ta_change",
            "ta_bb",
            "ta_macd",
            "ta_linreg",
            "ta_rci",
            "ta_cci",
            "ta_vwap",
            "ta_cum",
            "ta_percentile_nearest_rank",
            "ta_valuewhen",
            "ta_stoch",
            "ta_barssince",
            "ta_pivothigh",
            "ta_pivotlow",
            "math_sum",
            "math_avg",
        }
    )
    # These need ≥2 args for the first to be a source (1-arg = length on chart OHLC).
    _SERIES_SRC_MULTIARG: frozenset[str] = frozenset(
        {
            "highest",
            "lowest",
            "highestbars",
            "lowestbars",
            "rising",
            "falling",
            "vwma",
            "mfi",
            "ta_highest",
            "ta_lowest",
            "ta_highestbars",
            "ta_lowestbars",
            "ta_rising",
            "ta_falling",
            "ta_vwma",
            "ta_mfi",
        }
    )
    # Both operands can be series sources.
    _SERIES_SRC_BOTH: frozenset[str] = frozenset(
        {
            "crossover",
            "crossunder",
            "cross",
            "ta_crossover",
            "ta_crossunder",
            "ta_cross",
        }
    )

    def _call_func_key(self, func) -> str | None:
        """Normalize a Call.func node to bare or ta_* / math_* key for series marking."""
        if isinstance(func, ast.Specialize):
            func = func.value
        if isinstance(func, ast.Name):
            return func.id
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            ns = func.value.id
            if ns in ("ta", "math"):
                return f"{ns}_{func.attr}"
            # bare-style already covered by Name
        return None

    @staticmethod
    def _unwrap_call_arg(arg):
        """Unwrap Arg wrapper to (expr, keyword_name|None)."""
        if arg is None:
            return None, None
        if isinstance(arg, ast.Arg):
            return arg.value, getattr(arg, "name", None)
        return arg, None

    def _mark_name_series_param(self, expr) -> None:
        if isinstance(expr, ast.Name) and expr.id in self.local_vars:
            self.series_params.add(expr.id)

    def _mark_series_params(self, node) -> None:
        """Mark UDF params used as series: history subscripts or TA series sources."""
        if node is None or not hasattr(node, "_fields"):
            return
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
            if node.value.id in self.local_vars:
                self.series_params.add(node.value.id)
        if isinstance(node, ast.Call):
            key = self._call_func_key(node.func)
            if key is not None:
                pos: list = []
                kws: dict[str, object] = {}
                for raw in node.args or []:
                    expr, name = self._unwrap_call_arg(raw)
                    if name:
                        kws[str(name)] = expr
                    else:
                        pos.append(expr)
                # keyword source=...
                if "source" in kws:
                    self._mark_name_series_param(kws["source"])
                if key in self._SERIES_SRC_BOTH:
                    for e in pos[:2]:
                        self._mark_name_series_param(e)
                elif key in self._SERIES_SRC_ALWAYS:
                    if pos:
                        self._mark_name_series_param(pos[0])
                elif key in self._SERIES_SRC_MULTIARG:
                    # only mark first arg when a second positional (or length kw) exists
                    if len(pos) >= 2 or ("length" in kws and pos):
                        self._mark_name_series_param(pos[0])
                # valuewhen(condition, source, occurrence) — source is 2nd
                if key in ("valuewhen", "ta_valuewhen") and len(pos) >= 2:
                    self._mark_name_series_param(pos[0])  # cond series
                    self._mark_name_series_param(pos[1])  # source series
                # stoch(source, high, low, length) — first three can be series
                if key in ("stoch", "ta_stoch"):
                    for e in pos[:3]:
                        self._mark_name_series_param(e)
        for child in _iter_child_values(node):
            if isinstance(child, list):
                for c in child:
                    self._mark_series_params(c)
            else:
                self._mark_series_params(child)

    def _library_type_unsupported(self, td) -> str | None:
        """Return why an exported library type is outside this inline slice.

        Only scalar fields with literal or pure-arithmetic defaults are
        inlined. A UDT/array/map field needs nested type registration, so
        those types stay fail-closed (the constructor call reports this
        reason).
        """
        scalar = {"float", "int", "bool", "color", "string"}
        for stmt in getattr(td, "body", []) or []:
            if not (isinstance(stmt, ast.Assign) and isinstance(stmt.target, ast.Name)):
                return f"field {type(stmt).__name__} is not a scalar field"
            tag = self._type_spec_name(getattr(stmt, "type", None))
            if tag is not None and tag not in scalar:
                return f"field {stmt.target.id} has non-scalar type {tag}"
            val = getattr(stmt, "value", None)
            if val is not None and not self._library_default_literal(val):
                return f"field {stmt.target.id} has a non-literal default"
        return None

    @staticmethod
    def _library_default_literal(node) -> bool:
        """True for literal defaults and pure literal arithmetic (``1 + 1``).

        Constants, ``na`` / ``true`` / ``false``, unary ``+``/``-``, and binary
        combinations of those splice into the constructor as a value. Names
        and calls stay fail-closed so series state is not inlined here.
        """
        if isinstance(node, ast.Constant):
            return isinstance(node.value, (int, float, bool, str)) or node.value is None
        if isinstance(node, ast.UnaryOp) and isinstance(getattr(node, "op", None), (ast.USub, ast.UAdd)):
            return CompilerVisitor._library_default_literal(getattr(node, "operand", None))
        if isinstance(node, ast.BinOp):
            return CompilerVisitor._library_default_literal(
                getattr(node, "left", None)
            ) and CompilerVisitor._library_default_literal(getattr(node, "right", None))
        return isinstance(node, ast.Name) and node.id in ("na", "true", "false")

    @staticmethod
    def _library_called_names(fn) -> list[str]:
        """Call targets (``Name`` nodes) inside a library function body."""
        names: list[str] = []

        def walk(node: Any) -> None:
            if node is None or not hasattr(node, "_fields"):
                return
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Specialize):
                    f = f.value
                if isinstance(f, ast.Name):
                    names.append(f.id)
            for child in _iter_child_values(node):
                if isinstance(child, list):
                    for item in child:
                        walk(item)
                else:
                    walk(child)

        for stmt in getattr(fn, "body", []) or []:
            walk(stmt)
        return names

    @staticmethod
    def _rewrite_library_calls(fn, mapping: dict[str, str]) -> None:
        """Rename local callee ``Name`` nodes to their emitted Python names."""

        def walk(node) -> None:
            if node is None or not hasattr(node, "_fields"):
                return
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Specialize):
                    f = f.value
                if isinstance(f, ast.Name) and f.id in mapping:
                    f.id = mapping[f.id]
            for child in _iter_child_values(node):
                if isinstance(child, list):
                    for item in child:
                        walk(item)
                else:
                    walk(child)

        for stmt in getattr(fn, "body", []) or []:
            walk(stmt)

    def _rewrite_cross_library_aliases(self, tree, mapping: dict[str, str]) -> None:
        """Rewrite local import aliases once per function; skip shadowed names."""
        if not mapping:
            return

        def rewrite_root(attr: ast.Attribute) -> None:
            """Rewrite the root Name of an attribute chain if it is an alias."""
            cur: Any = attr
            while isinstance(cur, ast.Attribute):
                cur = cur.value
            if isinstance(cur, ast.Name) and cur.id in mapping and cur.id not in shadowed:
                cur.id = mapping[cur.id]

        def walk(node, shadowed: set[str]) -> None:
            if node is None or not hasattr(node, "_fields"):
                return
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Specialize):
                    f = f.value
                if isinstance(f, ast.Attribute):
                    # Nested forms like ``alias.Type.new(...)`` and
                    # ``alias.Type.method(...)`` must rewrite the root alias,
                    # not only one-level ``alias.fn(...)``.
                    rewrite_root(f)
            for child in _iter_child_values(node):
                if isinstance(child, list):
                    for item in child:
                        walk(item, shadowed)
                else:
                    walk(child, shadowed)

        for stmt in getattr(tree, "body", []) or []:
            if type(stmt).__name__ != "FunctionDef":
                continue
            params = {arg.name for arg in getattr(stmt, "args", []) or [] if hasattr(arg, "name")}
            locals_: set[str] = set()
            for body_stmt in getattr(stmt, "body", []) or []:
                self._collect_assigned_names(body_stmt, locals_)
            shadowed = params | locals_
            for body_stmt in getattr(stmt, "body", []) or []:
                walk(body_stmt, shadowed)

    def _library_function_unsupported(
        self,
        fn,
        params: set[str],
        local_names: set[str] | None = None,
        extra_namespaces: set[str] | None = None,
    ) -> str | None:
        """Return why an exported library function is outside this inline slice.

        Allowed: parameters, locals, literals, ``math.*``/``str.*``,
        the audited ``ta.*`` slice in ``allowed_ta``, a small set of pure bare
        builtins, and calls to same-library functions in *local_names*.
        Library constants (free names) and calls to functions
        outside the library must fail closed instead of becoming runtime
        NameErrors or silent na.
        """
        locals_: set[str] = set()
        for stmt in getattr(fn, "body", []) or []:
            self._collect_assigned_names(stmt, locals_)
        local_names = local_names or set()
        allowed_names = (
            set(params) | locals_ | {"true", "false", "na", "math", "str", "color"} | set(extra_namespaces or ())
        )
        allowed_calls = {
            "abs",
            "min",
            "max",
            "round",
            "int",
            "float",
            "bool",
            "nz",
            "na",
            "fixnan",
        } | local_names
        allowed_namespaces = {"math", "str"} | (extra_namespaces or set())
        # Numeric kernels proved inline-safe: two library call sites (close
        # and open) match interpret on a short series. Shared intermediate
        # arrays (hma/dema/tema), swma's close fallback, wpr warmup, crossover
        # history, and tuple returns stay fail-closed — not the whole ta.*.
        allowed_ta = {
            "alma",
            "atr",
            "bbw",
            "change",
            "cmo",
            "cum",
            "dev",
            "ema",
            "falling",
            "highest",
            "highestbars",
            "kama",
            "linreg",
            "lowest",
            "lowestbars",
            "median",
            "mfi",
            "mom",
            "obv",
            "percentrank",
            "rising",
            "rma",
            "roc",
            "rsi",
            "sma",
            "stdev",
            "sum",
            "tr",
            "variance",
            "vwma",
            "wma",
        }

        def walk(node: Any) -> str | None:
            if node is None or not hasattr(node, "_fields"):
                return None
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Specialize):
                    f = f.value
                if isinstance(f, ast.Name):
                    # A local function name is valid only as a call target; a
                    # bare reference stays fail-closed (no Python free name).
                    if f.id not in allowed_calls:
                        return f"calls unsupported function {f.id}"
                elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
                    if f.value.id == "ta":
                        if f.attr not in allowed_ta:
                            return f"calls unsupported ta function ta.{f.attr}"
                    elif f.value.id not in allowed_namespaces:
                        return f"calls unsupported namespace {f.value.id}"
                else:
                    err = walk(f)
                    if err:
                        return err
                # Do not walk ``func`` as a value: allowed builtins are not
                # free names (``abs(a)`` was falsely rejected before).
                for child in getattr(node, "args", []) or []:
                    err = walk(child)
                    if err:
                        return err
                return None
            if isinstance(node, ast.Name) and node.id not in allowed_names:
                return f"uses unsupported name {node.id}"
            for child in _iter_child_values(node):
                if isinstance(child, list):
                    for item in child:
                        err = walk(item)
                        if err:
                            return err
                else:
                    err = walk(child)
                    if err:
                        return err
            return None

        for stmt in getattr(fn, "body", []) or []:
            err = walk(stmt)
            if err:
                return err
        return None

    def _collect_assigned_names(self, node, out: set[str]) -> None:
        """Collect Name targets of Assign/ReAssign in a subtree."""
        if node is None or not hasattr(node, "_fields"):
            return
        if isinstance(node, (ast.Assign, ast.ReAssign)):
            t = node.target
            if isinstance(t, ast.Name):
                out.add(t.id)
            elif isinstance(t, ast.Tuple):
                for el in getattr(t, "elts", []) or []:
                    if isinstance(el, ast.Name):
                        out.add(el.id)
        for child in _iter_child_values(node):
            if isinstance(child, list):
                for c in child:
                    self._collect_assigned_names(c, out)
            else:
                self._collect_assigned_names(child, out)

    def _collect_history_names(self, node, out: set[str]) -> None:
        """Collect Name bases of history Subscripts (x[1], x[n])."""
        if node is None or not hasattr(node, "_fields"):
            return
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
            out.add(node.value.id)
        for child in _iter_child_values(node):
            if isinstance(child, list):
                for c in child:
                    self._collect_history_names(c, out)
            else:
                self._collect_history_names(child, out)

    def _collect_var_names(self, node, out: set[str]) -> None:
        """Collect Name targets of ``var`` / ``varip`` Assign in a subtree."""
        if node is None or not hasattr(node, "_fields"):
            return
        if isinstance(node, ast.Assign):
            mode = getattr(node, "mode", None)
            if mode is not None and type(mode).__name__ in ("Var", "VarIp"):
                t = node.target
                if isinstance(t, ast.Name):
                    out.add(t.id)
                elif isinstance(t, ast.Tuple):
                    for el in getattr(t, "elts", []) or []:
                        if isinstance(el, ast.Name):
                            out.add(el.id)
        for child in _iter_child_values(node):
            if isinstance(child, list):
                for c in child:
                    self._collect_var_names(c, out)
            else:
                self._collect_var_names(child, out)

    def _emit_period(self, expr: str, default: str = "0") -> str:
        """NaN-safe period/length coercion for TA and for-loops."""
        e = (expr or "").strip()
        if not e:
            return default
        # plain int literal
        if re.fullmatch(r"-?\d+", e):
            return e
        if self.object_mode:
            return f"safe_period({e}, {default})"
        return f"(0 if ({e}) != ({e}) else int({e}))"

    @staticmethod
    def _const_positive_int(expr: str) -> int | None:
        """Compile-time positive int, or None when the period is dynamic."""
        e = (expr or "").strip()
        if not re.fullmatch(r"-?\d+", e):
            return None
        n = int(e)
        return n if n > 0 else None

    def _emit_loop_assign(self, target_store: str, node) -> str:
        prev = self._loop_result_target
        self._loop_result_target = target_store
        try:
            return self.visit(node)
        finally:
            self._loop_result_target = prev

    @staticmethod
    def _is_simple_loop_result(expr: str) -> bool:
        e = (expr or "").strip()
        if not e or "\n" in e:
            return False
        lead = e.split(None, 1)[0]
        return lead not in {
            "if",
            "elif",
            "else",
            "for",
            "while",
            "return",
            "break",
            "continue",
            "try",
            "with",
            "def",
            "class",
        }

    def _emit_loop_body_stmt(self, stmt, *, is_last: bool) -> str | None:
        target_store = self._loop_result_target
        if is_last and target_store:
            if isinstance(stmt, ast.Expr):
                val = self.visit(stmt.value)
                return f"{target_store} = {val}" if val else None
            if isinstance(stmt, (ast.Assign, ast.ReAssign)) and isinstance(stmt.target, ast.Name):
                line = self.visit(stmt)
                lhs = self.visit(ast.Name(id=stmt.target.id, ctx=ast.Load()))
                parts: list[str] = []
                if line:
                    parts.append(line)
                parts.append(f"{target_store} = {lhs}")
                return "\n".join(parts)
            val = self.visit(stmt)
            if not val:
                return None
            if self._is_simple_loop_result(val):
                return f"{val}\n{target_store} = {val}"
            return val
        val = self.visit(stmt)
        return val or None

    @staticmethod
    def _for_end_rebinds_counter(node: Any, target: str) -> bool:
        """True when ``to`` reads *target* and contains no call.

        A second visit after the counter is bound emits the scalar. A call
        in ``to`` is left alone so TA state is not allocated twice.
        """
        stack: list[Any] = [node]
        saw = False
        while stack:
            current = stack.pop()
            if current is None:
                continue
            if isinstance(current, ast.Call):
                return False
            if isinstance(current, ast.Name) and current.id == target:
                saw = True
            fields = getattr(current, "_fields", None)
            if not fields:
                continue
            for fname in fields:
                child = getattr(current, fname, None)
                if isinstance(child, list):
                    stack.extend(child)
                elif getattr(child, "_fields", None):
                    stack.append(child)
        return saw

    def visit_ForTo(self, node: ast.ForTo):
        target = node.target.id if isinstance(node.target, ast.Name) else self.visit(node.target)
        if isinstance(node.target, ast.Name) and target in self._MODULE_SHADOW_IDENTS:
            target = self._protect_module_shadow(target)
        start = self.visit(node.start)
        end = self.visit(node.end)
        # Pine: omitted ``by`` → +1 when from<=to, -1 when from>to
        # (``for i = size-1 to 0`` must walk downward; hardcoding 1 is a no-op).
        has_explicit_step = getattr(node, "step", None) is not None
        step = self.visit(node.step) if has_explicit_step else None
        # Loop counter is a per-bar scalar. Do NOT force in_function=True for
        # script-level loops — that turned series assigns into float locals
        # (``base = close_arr[i]``) which then failed on history (``base[1]``).
        added_local = False
        added_scalar = False
        # Always track as loop counter so history on the counter never treats it
        # as a series array (``i[1]`` → na, not ``i[__bar_idx-1]``).
        self.loop_counters.add(target)
        if self.in_function:
            if target not in self.local_vars:
                self.local_vars.add(target)
                added_local = True
        elif target not in self.scalar_vars:
            self.scalar_vars.add(target)
            added_scalar = True
        # Re-read of ``to`` must see the counter, not the series the name
        # denoted before the loop (``i = 5`` then ``for i = 0 to i``).
        # The first read stays the pre-bind expression. Calls are not
        # visited twice — that would allocate a second TA state buffer.
        end_refresh = end
        if not isinstance(node.end, ast.Constant) and self._for_end_rebinds_counter(node.end, target):
            end_refresh = self.visit(node.end)
        end_tmp = f"__end_{target}"
        # Constant ``to`` cannot change. A name / call is re-read each iteration
        # (Pine v6). Step direction stays the value captured at loop entry.
        dynamic_end = not isinstance(node.end, ast.Constant)
        if has_explicit_step:
            step_expr = step if step is not None else "1"
        # Auto-step from start vs end at loop entry.
        # Numeric path: bare compare (na_num is Python-only — breaks njit).
        elif self.object_mode:
            step_expr = f"(1 if (na_num({target}) <= na_num({end_tmp})) else -1)"
        else:
            step_expr = f"(1 if ({target}) <= ({end_tmp}) else -1)"
        lines: list[str] = []
        if self._loop_result_target:
            lines.append(f"{self._loop_result_target} = np.nan")
        lines.extend(
            [
                # First ``to`` sees the pre-loop binding. Assigning the counter
                # first hides a scalar ``i`` from ``for i = 0 to i``.
                f"{end_tmp} = {end}",
                f"{target} = {start}",
                f"__step_{target} = {step_expr}",
                f"while ({target} <= {end_tmp}) if __step_{target} > 0 else ({target} >= {end_tmp}):",
            ]
        )
        inc = f"{target} += __step_{target}"
        if dynamic_end:
            # Re-read ``to`` while the counter still has this iteration's value,
            # then increment. Refreshing after ``i += step`` makes ``for i = 0 to i``
            # chase itself. ``continue`` uses the same snippet.
            inc = f"{end_tmp} = {end_refresh}\n{inc}"
        self._loop_inc_stack.append(inc)
        try:
            body = list(node.body or [])
            for i, stmt in enumerate(body):
                val = self._emit_loop_body_stmt(stmt, is_last=i == len(body) - 1)
                if val:
                    val = val.replace("\n", "\n    ")
                    lines.append(f"    {val}")
        finally:
            self._loop_inc_stack.pop()
            self.loop_counters.discard(target)
        lines.append("    " + inc.replace("\n", "\n    "))
        if added_local:
            self.local_vars.discard(target)
        if added_scalar:
            self.scalar_vars.discard(target)
        return "\n".join(lines)

    def visit_ForIn(self, node: ast.ForIn):
        """``for eachLine in id`` — iterate array/collection handles (object mode).

        Pine ``for [index, value] in arr`` is lowered to ``enumerate``.
        Maps (``for [k, v] in m``) use ``dict.items()`` so ``v`` is the value,
        not the key (``enumerate`` of a dict yields ``(i, key)``).
        """
        self.object_mode = True
        iterable = self.visit(node.iter)
        added_names: list[str] = []
        # Tuple target: for [index, value] in collection
        if isinstance(node.target, ast.Tuple) and getattr(node.target, "elts", None):
            elts = node.target.elts
            names: list[str] = []
            for el in elts:
                if isinstance(el, ast.Name):
                    py = self._py_ident(el.id)
                    names.append(py)
                    self.loop_counters.add(el.id)
                    added_names.append(el.id)
                    if self.in_function:
                        self.local_vars.add(el.id)
                else:
                    names.append(self.visit(el))
            for nm in names:
                self.loop_counters.add(nm)
                added_names.append(nm)
                if self.in_function:
                    self.local_vars.add(nm)
                else:
                    self.scalar_vars.add(nm)
            if len(names) == 2:
                # Arrays: ``for [index, value] in arr`` → enumerate.
                # Maps: ``for [k, v] in m`` → dict.items() (not keys+indexes).
                tgt = f"{names[0]}, {names[1]}"
                is_map_iter = False
                if isinstance(node.iter, ast.Name) and (
                    node.iter.id in self.map_vars or self.ident_map.get(node.iter.id, node.iter.id) in self.map_vars
                ):
                    is_map_iter = True
                elif iterable in self.map_vars:
                    is_map_iter = True
                if is_map_iter:
                    lines = [
                        f"for {tgt} in ({iterable}.items() if isinstance({iterable}, dict) "
                        f"else enumerate(safe_iter({iterable}))):"
                    ]
                else:
                    lines = [f"for {tgt} in enumerate(safe_iter({iterable})):"]
            else:
                tgt = ", ".join(names)
                lines = [f"for {tgt} in safe_iter({iterable}):"]
        else:
            target = node.target.id if isinstance(node.target, ast.Name) else self.visit(node.target)
            if isinstance(node.target, ast.Name) and target in self._MODULE_SHADOW_IDENTS:
                target = self._protect_module_shadow(target)
            self.loop_counters.add(target)
            added_names.append(target)
            if self.in_function:
                if target not in self.local_vars:
                    self.local_vars.add(target)
            elif target not in self.scalar_vars:
                self.scalar_vars.add(target)
            # Guard non-iterables (float/NaN from mis-typed series) so the bar loop
            # does not raise ``float is not iterable``.
            lines = [f"for {target} in safe_iter({iterable}):"]
        if self._loop_result_target:
            lines.insert(0, f"{self._loop_result_target} = np.nan")
        try:
            n = 0
            body = list(node.body or [])
            for i, stmt in enumerate(body):
                val = self._emit_loop_body_stmt(stmt, is_last=i == len(body) - 1)
                if val:
                    val = val.replace("\n", "\n    ")
                    lines.append(f"    {val}")
                    n += 1
            if n == 0:
                lines.append("    pass")
        finally:
            for nm in added_names:
                self.loop_counters.discard(nm)
                if self.in_function:
                    # keep if also a normal local; only added for loop scope
                    pass
                else:
                    # loop var is ephemeral per-bar
                    self.scalar_vars.discard(nm)
        return "\n".join(lines)

    def visit_While(self, node: ast.While):
        test = self._as_bool_cond(self.visit(node.test), node=node.test)
        # Keep ambient in_function; do not force True (same rationale as ForTo).
        lines = [f"while {test}:"]
        if self._loop_result_target:
            lines.insert(0, f"{self._loop_result_target} = np.nan")
        n = 0
        body = list(node.body or [])
        for i, stmt in enumerate(body):
            val = self._emit_loop_body_stmt(stmt, is_last=i == len(body) - 1)
            if val:
                val = val.replace("\n", "\n    ")
                lines.append(f"    {val}")
                n += 1
        if n == 0:
            lines.append("    pass")
        return "\n".join(lines)

    def visit_Break(self, node: ast.Break):
        return "break"

    def visit_Continue(self, node: ast.Continue):
        if self._loop_inc_stack:
            return f"{self._loop_inc_stack[-1]}\ncontinue"
        return "continue"

    def visit_BoolOp(self, node: ast.BoolOp):
        # Pine v5 evaluates both operands so series state inside the right
        # side stays continuous (v6 made and/or lazy). Bitwise ops on bools
        # evaluate every operand and compile under Numba / object mode.
        # pine_bool, not bool: Python bool(nan) is True.
        op = " & " if isinstance(node.op, ast.And) else " | "
        parts = [f"pine_bool({self.visit(v)})" for v in node.values]
        return f"({op.join(parts)})"

    def visit_UnaryOp(self, node: ast.UnaryOp):
        operand = self.visit(node.operand)
        if isinstance(node.op, ast.Not):
            # pine_not(na) is na. Python ``not np.nan`` is False.
            return f"pine_not({operand})"
        # Object-mode: ``-None`` / ``+None`` must not TypeError
        if isinstance(node.op, (ast.UAdd, ast.USub)):
            operand = self._na_wrap_num(operand)
        if isinstance(node.op, ast.UAdd):
            return f"(+{operand})"
        if isinstance(node.op, ast.USub):
            return f"(-{operand})"
        return operand

    def visit_Conditional(self, node: ast.Conditional):
        test = self._pine_bool_expr(self.visit(node.test))
        return f"({self.visit(node.body)} if {test} else {self.visit(node.orelse)})"

    def visit_Tuple(self, node: ast.Tuple):
        return "(" + ", ".join(self.visit(e) for e in node.elts) + ")"
