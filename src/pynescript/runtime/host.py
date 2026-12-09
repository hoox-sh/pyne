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

"""Pine Script runtime host (bar-loop) for Pro API and library callers.

:class:`Runtime` walks OHLCV bars in interpret mode (AST evaluator) or runs
the Numba/object compile pipeline. Host context includes ``syminfo``,
``timeframe``, ``barstate``, ``chart``, and lazy UTC calendar fields. Used by
``POST /run`` and CLI/showcase tools that need the same host semantics.

**Public import path:** :mod:`pynescript.runtime` (this module is the
implementation). ``backend.runtime`` re-exports the same symbols for
backward compatibility.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import sys
import time
import uuid

from sys import intern
from typing import Any

from pynescript import stats as _stats
from pynescript.ast.evaluator.builtins.timeframe import _period_flags
from pynescript.ast.helper import _scrub_pine_call_sites
from pynescript.ast.helper import parse
from pynescript.debug import scope_enabled as _debug_scope
from pynescript.debug import scoped_debug
from pynescript.util.time_parts import utc_parts_from_ms

from .evaluator import CustomEvaluator
from .series import make_pine_series
from .series import parse_max_bars_back_from_source
from .series import pineseries_history_length
from .series import resolve_series_cap
from .series import series_cap_enabled
from .series import series_cap_limit
from .series import series_ring_enabled
from .series import trim_series_lists


_log = logging.getLogger(__name__)

#: Emit one debug line for this module when ``PYNE_DEBUG`` is enabled.
_dbg = scoped_debug(__name__, _log)


def _dbg_on() -> bool:
    """Fast gate for this module's debug logging (``PYNE_DEBUG``)."""
    return _debug_scope(__name__)


def _swallow(exc: BaseException, *, what: str = "") -> None:
    """Record an intentionally ignored exception (visible under ``PYNE_DEBUG``).

    Host plumbing is best-effort in a lot of places: metrics, logger buffers,
    optional evaluator attributes, or a data feed that may fall back to mock
    bars. Those paths must never abort a run, but a bare ``pass`` also hides
    real bugs (a broken trail ratchet, a plot column that failed to extend).

    Keep the behaviour and make the drop observable. ``_dbg`` is a no-op
    unless ``PYNE_DEBUG`` is set, so the disabled path stays free.
    """
    caller = sys._getframe(1).f_code.co_name
    if what:
        _dbg("ignored %s (%s) in %s(): %s", what, type(exc).__name__, caller, exc)
    else:
        _dbg("ignored %s in %s(): %s", type(exc).__name__, caller, exc)


# Bare calendar series keys (Pine time components written into host context).
_CAL_KEYS: tuple[str, ...] = (
    "year",
    "month",
    "dayofmonth",
    "hour",
    "minute",
    "second",
    "dayofweek",
)
_CAL_KEY_SET: frozenset[str] = frozenset(_CAL_KEYS)

# fill() needs plot() to return Plot handles (PlotRegistry).
_FILL_CALL_RE = re.compile(r"\bfill\s*\(")


def _env_truthy(name: str, default: bool = False) -> bool:
    """Parse common truthy env strings (``1``/``true``/``yes``/``on``)."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _drop_as_series_cache(ev: Any) -> None:
    """Reuse the per-bar PineSeries reversal dict instead of reallocating it."""
    try:
        cache = ev._pine_as_series_cache
    except AttributeError:
        cache = None
    if type(cache) is dict:
        cache.clear()
    else:
        ev._pine_as_series_cache = {}


class LazyCalendarContext(dict):
    """Host context that materializes UTC calendar fields on first read.

    Phase 1.4 — bar loop only records bar open time via :meth:`set_bar_time`.
    ``year`` / ``month`` / ``dayofmonth`` / ``hour`` / ``minute`` / ``second`` /
    ``dayofweek`` are filled with :func:`utc_parts_from_ms` the first time any
    of those keys is accessed on the bar.

    Scripts that never read calendar series (including false-positive name
    hits such as ``dayofweek.monday`` enum constants) pay near-zero calendar
    cost. Scripts that read them keep the integer-math path (no per-access
    ``datetime``).
    """

    __slots__ = ("_cal_filled", "_cal_ms")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cal_ms: int | float | None = None
        self._cal_filled: bool = False

    def set_bar_time(self, ms: int | float) -> None:
        """Advance bar open time; drop prior-bar calendar cache if materialised."""
        if self._cal_filled:
            dpop = dict.pop
            for k in _CAL_KEYS:
                dpop(self, k, None)
            self._cal_filled = False
        self._cal_ms = ms

    def _materialize(self) -> None:
        if self._cal_filled:
            return
        ms = self._cal_ms
        if ms is None:
            ms = 0
        try:
            parts = utc_parts_from_ms(ms)
        except (ValueError, OverflowError, TypeError):
            self._cal_filled = True
            return
        # Fill only missing keys so explicit user assignments survive.
        dset = dict.__setitem__
        dhas = dict.__contains__
        for name in _CAL_KEYS:
            if not dhas(self, name):
                dset(self, name, getattr(parts, name))
        self._cal_filled = True

    def __getitem__(self, key: Any) -> Any:  # type: ignore[override]
        if key in _CAL_KEY_SET and not self._cal_filled:
            # Honour explicit user assignment without forcing civil-date math.
            if dict.__contains__(self, key):
                return dict.__getitem__(self, key)
            self._materialize()
            return dict.__getitem__(self, key)
        return dict.__getitem__(self, key)

    def get(self, key: Any, default: Any = None) -> Any:  # type: ignore[override]
        if key in _CAL_KEY_SET:
            try:
                return self[key]
            except KeyError:
                return default
        return dict.get(self, key, default)


# Derived built-in series — skip update/append when script never names them.
_HL2_RE = re.compile(r"\bhl2\b")
_HLC3_RE = re.compile(r"\bhlc3\b")
_OHLC4_RE = re.compile(r"\bohlc4\b")
_TR_RE = re.compile(r"\btr\b")
_TIME_CLOSE_RE = re.compile(r"\btime_close\b")
# ta.vwap() / vwap with no source defaults to hlc3 (name may be absent).
_VWAP_RE = re.compile(r"\b(?:ta\.)?vwap\b")
# ta.ao / bare v4 ao is SMA(hl2,5)-SMA(hl2,34); identifier hl2 is often absent.
_AO_RE = re.compile(r"\b(?:ta\.)?ao\b")
# input.source dropdown can pick hl2/hlc3/ohlc4/tr even when those ids are absent.
_INPUT_SOURCE_RE = re.compile(r"\binput\.source\b")


def _scan_text_with_libraries(source_code: str, libraries: list[dict[str, Any]] | None) -> str:
    """Consumer source with registered library sources appended.

    Host capability detection (which derived series to maintain) must also
    see library bodies — a library referencing ``hl2`` hides it from the
    consumer's text. Strategy/alert gating stays consumer-only.
    """
    if not libraries:
        return source_code
    parts = [source_code]
    for lib in libraries:
        if not isinstance(lib, dict):
            continue
        src = lib.get("source")
        if isinstance(src, str) and src:
            parts.append(src)
    return "\n".join(parts)


# Strategy snapshot / drain only when the script actually uses the broker.
_STRATEGY_NAME_RE = re.compile(r"\bstrategy\b")
# Post-loop alert export — skip import when source has no alert() / alertcondition().
_ALERT_CALL_RE = re.compile(r"\balert(?:condition)?\s*\(")

# Parse trees: process-level LRU lives in ``pynescript.ast.helper.parse``
# (sha256(source)+mode, PYNE_PARSE_CACHE / PYNE_PARSE_CACHE_MAX). Host keeps
# a thin _parse_script wrapper for call-site clarity.

# Host-side compile cache (raw source sha256 → CompiledScript). Avoids re-running
# corpus sanitize + engine cache lookup on every mode=compile warm re-eval.
# Engine still has its own LRU; this is a thin SoT host short-circuit.
_HOST_COMPILE_CACHE: dict[str, Any] = {}
_HOST_COMPILE_CACHE_MAX = 64

# Auto-mode negative cache: source sha256 → compile failure reason. Skips re-transpile
# after a deterministic compile-time failure (not data-dependent runtime errors).
_HOST_COMPILE_FAIL_CACHE: dict[str, str] = {}
_HOST_COMPILE_FAIL_CACHE_MAX = 128

# Compiler package availability for mode=auto prefilter (None = not probed yet).
# Numba is NOT required for eligibility — object-mode compile is pure-Python.
_HAS_COMPILER: bool | None = None

# Structured Runtime error kinds (surfaced as ``error_kind`` on failure payloads).
# API always keeps the legacy string ``error`` field for backward compatibility.
ERROR_KIND_PARSE = "parse"
ERROR_KIND_COMPILE = "compile"
ERROR_KIND_RUNTIME = "runtime"
ERROR_KIND_DATA = "data"
ERROR_KIND_ORDER = "order"
ERROR_KIND_MODE = "mode"


def _error_payload(
    message: str,
    *,
    kind: str,
    exc: BaseException | None = None,
    bar_index: int | None = None,
    bar_time: Any = None,
) -> dict[str, Any]:
    """Build a classified Runtime error dict (fail-closed host contract).

    Always includes ``error`` (human message). Adds ``error_kind`` and optional
    ``error_type`` / ``error_bar`` / ``error_bar_time`` for hosts and tests.
    """
    body: dict[str, Any] = {
        "error": message,
        "error_kind": kind,
    }
    if exc is not None:
        body["error_type"] = type(exc).__name__
    if bar_index is not None:
        body["error_bar"] = int(bar_index)
    if bar_time is not None:
        body["error_bar_time"] = bar_time
    return body


def _format_exc_message(prefix: str, exc: BaseException) -> str:
    """``Prefix: TypeName: detail`` (omit redundant type when message already names it)."""
    et = type(exc).__name__
    detail = str(exc).strip() or et
    # Avoid "TypeError: TypeError: …" when str(exc) is empty-ish
    if detail == et:
        return f"{prefix}: {et}"
    return f"{prefix}: {et}: {detail}"


def _clear_pine_logger() -> None:
    """Reset the global Pine ``log.*`` buffer so runs do not leak messages."""
    try:
        from pynescript.ast.evaluator.builtins.logging import get_logger

        get_logger().clear()
    except Exception as _exc:  # logging is optional host plumbing
        _swallow(_exc, what="clear Pine log buffer")


def _export_pine_logs() -> list[dict[str, str]]:
    """Export Pine ``log.*`` messages as JSON-safe ``{level, message}`` dicts."""
    try:
        from pynescript.ast.evaluator.builtins.logging import get_logger

        return [{"level": str(level).lower(), "message": str(message)} for level, message in get_logger().get_logs()]
    except Exception:
        return []


def _export_line_profile(evaluator: Any) -> list[dict[str, Any]]:
    """Convert evaluator ``_pine_line_profile`` map into AXIS gutter rows."""
    raw = getattr(evaluator, "_pine_line_profile", None)
    if not isinstance(raw, dict) or not raw:
        return []
    total = 0.0
    for v in raw.values():
        try:
            total += float(v[0])
        except (TypeError, ValueError, IndexError) as _exc:
            _swallow(_exc)
    denom = total if total > 0 else 1.0
    lines: list[dict[str, Any]] = []
    for ln, bucket in sorted(raw.items(), key=lambda kv: int(kv[0])):
        try:
            line_no = int(ln)
            ms = float(bucket[0])
            execs = int(bucket[1])
        except (TypeError, ValueError, IndexError):
            continue
        if line_no < 1:
            continue
        lines.append(
            {
                "line": line_no,
                "ms": round(ms, 3),
                "execs": execs,
                "pct": round((ms / denom) * 100.0, 2),
            }
        )
    return lines


def _build_run_profile(
    *,
    total_ms: float,
    bars: int,
    mode: str,
    parse_ms: float = 0.0,
    eval_ms: float = 0.0,
    lines: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Phase timings (+ optional per-line cost when profiler is on)."""
    return {
        "total_ms": round(float(total_ms), 3),
        "bars": int(bars),
        "mode": mode,
        "phases": {
            "parse_ms": round(float(parse_ms), 3),
            "eval_ms": round(float(eval_ms), 3),
        },
        "lines": list(lines or []),
    }


def _record_run_stats(
    result: dict[str, Any],
    *,
    total_ms: float,
    bars: int,
    mode: str,
    parse_ms: float,
    eval_ms: float,
) -> None:
    """Fold one finished run into the process stats (``GET /stats``).

    Runs on every ``/run`` (interpret, compile, auto, or error payload), so the
    counts and latency percentiles on ``/stats`` match real traffic. Always
    wrapped in a ``try`` so stats bookkeeping can never fail a run.
    """
    try:
        _stats.count("run.total")
        _stats.count("run.bars", bars)
        _stats.latency("run.total", total_ms / 1000.0)
        _stats.latency("run.parse", parse_ms / 1000.0)
        _stats.latency("run.eval", eval_ms / 1000.0)
        _stats.count("run.mode_resolved", dim=mode)

        error = result.get("error")
        if error:
            _stats.count("run.errors")
            _stats.count("run.error_kind", dim=str(result.get("error_kind") or "unknown"))
            _dbg(
                "run finished with error mode=%s kind=%s bars=%d total=%.2fms parse=%.2fms eval=%.2fms: %s",
                mode,
                result.get("error_kind"),
                bars,
                total_ms,
                parse_ms,
                eval_ms,
                error,
            )
        else:
            _dbg(
                "run finished mode=%s bars=%d total=%.2fms parse=%.2fms eval=%.2fms backend=%s fallback=%s",
                mode,
                bars,
                total_ms,
                parse_ms,
                eval_ms,
                result.get("auto_backend"),
                result.get("compile_fallback_reason"),
            )

        if result.get("timed_out"):
            _stats.count("run.timed_out")
        auto_backend = result.get("auto_backend")
        if auto_backend:
            _stats.count("run.auto_backend", dim=str(auto_backend))
        fallback = result.get("compile_fallback_reason")
        if fallback:
            _stats.count("run.compile_fallbacks")
            _stats.count("run.compile_fallback_reasons", dim=str(fallback)[:120])
        if result.get("compile_cached") is not None:
            _stats.count("run.compile_cached", 1 if result.get("compile_cached") else 0)
        if result.get("object_mode"):
            _stats.count("run.object_mode")
        if result.get("nopython_fallback_reason"):
            _stats.count("run.nopython_fallback")
    except Exception as _exc:  # stats must never break a run
        _swallow(_exc, what="record run stats")


def _attach_logs_profile(
    result: dict[str, Any],
    *,
    total_ms: float,
    bars: int,
    mode: str,
    parse_ms: float = 0.0,
    eval_ms: float = 0.0,
    lines: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Attach top-level and ``meta`` ``logs`` / ``profile`` fields to a result dict.

    Also the single choke point every interpret / compile / error return path
    funnels through, so runtime stats are recorded exactly once per run here
    rather than at each of the dozen return sites.
    """
    _record_run_stats(result, total_ms=total_ms, bars=bars, mode=mode, parse_ms=parse_ms, eval_ms=eval_ms)
    logs = _export_pine_logs()
    profile = _build_run_profile(
        total_ms=total_ms,
        bars=bars,
        mode=mode,
        parse_ms=parse_ms,
        eval_ms=eval_ms,
        lines=lines,
    )
    result["logs"] = logs
    result["profile"] = profile
    meta = result.get("meta")
    if not isinstance(meta, dict):
        meta = {}
        result["meta"] = meta
    meta["logs"] = logs
    meta["profile"] = profile
    return result


def _has_top_level_import(source_code: str) -> bool:
    """True only for a real top-level Pine ``import`` statement.

    The cheap line regex is only a prefilter: a multi-line string can contain a
    line that starts with ``import``. Parse those candidates and inspect the
    AST body so eligibility/fail-closed do not reject string contents.
    """
    src = source_code or ""
    if not re.search(r"(?m)^\s*import\s+\S+", src):
        return False
    try:
        tree = parse(src)
    except Exception:
        # Unparseable candidate: fail closed (treat as import) so callers do
        # not silently compile a library-dependent script.
        return True
    body = getattr(tree, "body", None) or []
    return any(type(stmt).__name__ == "Import" for stmt in body)


def _json_safe_number(x: Any) -> float | None:
    """Map NaN/±Inf (and numpy scalars) to ``None`` for strict JSON / browsers."""
    if x is None:
        return None
    try:
        # numpy scalar → python
        if hasattr(x, "item") and not isinstance(x, (bytes, str, dict, list)):
            x = x.item()
    except (AttributeError, TypeError, ValueError) as _exc:
        _swallow(_exc, what="coerce numpy scalar to a Python number")
    if isinstance(x, bool):
        return float(x)
    if isinstance(x, (int, float)):
        fx = float(x)
        if math.isnan(fx) or math.isinf(fx):
            return None
        return fx
    return None


def _color_str(c: Any) -> str | None:
    """JSON-safe color for plot_meta / bgcolor cells."""
    if c is None:
        return None
    t = type(c)
    if t is str:
        return c if c else None
    if t is int:
        return f"#{c & 0xFFFFFF:06X}"
    to_rgba = getattr(c, "to_rgba", None)
    if callable(to_rgba):
        try:
            return str(to_rgba())
        except Exception as _exc:
            _swallow(_exc, what="render colour as rgba")
    to_hex = getattr(c, "to_hex", None)
    if callable(to_hex):
        try:
            return str(to_hex())
        except Exception as _exc:
            _swallow(_exc, what="render colour as hex")
    s = str(c)
    return s if s else None


def _json_plot_value(v: Any, kind: str) -> Any:
    """JSON-safe series cell for plot / bgcolor / plotshape kinds."""
    if v is None:
        return None
    # Unresolved library imports use a chainable stub whose ``__getattr__``
    # returns self — so ``hasattr(stub, "to_rgba")`` is True and would
    # otherwise serialize as ``"<PineImportStub …>"`` via ``_color_str``.
    if getattr(v, "__pine_import_stub__", False):
        return None
    t = type(v)
    if kind == "bgcolor":
        if t is str:
            return v if v else None
        return _color_str(v)
    if kind in ("plotshape", "plotchar"):
        if t is bool:
            return True if v else None
        if t is int or t is float:
            try:
                fv = float(v)
                if fv != fv:  # NaN
                    return None
                return True if fv != 0.0 else None
            except (TypeError, ValueError):
                return True if v else None
        return True if v else None
    if kind == "plotarrow":
        if t is bool:
            return float(v)
        if t is int or t is float:
            try:
                fv = float(v)
                return None if fv != fv else v
            except (TypeError, ValueError):
                return None
        return None
    # line / hline numeric. Non-numeric strings (library import stubs,
    # unresolved symbols) must not appear as plot series cells — AXIS
    # and interpret/compile parity treat them as ``na`` (null).
    if t is float or t is int:
        try:
            fv = float(v)
            return None if fv != fv else v
        except (TypeError, ValueError):
            return None
    if t is bool:
        return float(v)
    if t is str:
        s = v.strip()
        if not s or s.startswith("<PineImportStub") or s.startswith("<"):
            return None
        try:
            fv = float(s)
            return None if fv != fv else fv
        except (TypeError, ValueError):
            return None
    to_rgba = getattr(type(v), "to_rgba", None)
    to_hex = getattr(type(v), "to_hex", None)
    if callable(to_rgba) or callable(to_hex):
        return _color_str(v)
    return None


# Capture already stores JSON-safe cells for these kinds (fill series is all-null).
_PACK_READY_KINDS: frozenset[str] = frozenset(
    {
        "plot",
        "hline",
        "bgcolor",
        "barcolor",
        "fill",
        "plotshape",
        "plotchar",
        "plotarrow",
        "plotbar",
        "plotcandle",
    }
)


def _fill_edge_series_key(
    series_map: dict[str, list[Any]],
    plot_meta: dict[str, dict[str, Any]],
    ref: Any,
    used: set[str],
) -> str | None:
    """Map a fill plot1/plot2 title to a packed series key (unique after title clash)."""
    if ref is None:
        return None
    name = str(ref).strip()
    if not name:
        return None
    if name in series_map and name not in used:
        return name
    for key, meta in plot_meta.items():
        if key in used:
            continue
        if meta.get("title") == name or meta.get("orig_title") == name:
            if key in series_map:
                return key
    prefix = name + "_"
    for key in series_map:
        if key in used:
            continue
        if key == name or key.startswith(prefix):
            return key
    return None


def _hline_fill_constant(values: list[Any]) -> list[Any]:
    """Fill hline None gaps with the first known price (in-place when possible)."""
    fill = None
    has_none = False
    for v in values:
        if v is None:
            has_none = True
        elif fill is None:
            fill = v
        if fill is not None and has_none:
            break
    if fill is None or not has_none:
        return values
    for i, v in enumerate(values):
        if v is None:
            values[i] = fill
    return values


def _pack_interpret_plot_columns(
    value_cols: list[list[Any]],
    meta_list: list[dict[str, Any]],
    *,
    bars_done: int = 0,
    pack_dirty: bool = False,
) -> tuple[dict[str, list[Any]], dict[str, dict[str, Any]], list[Any]]:
    """Build ``series`` / ``plot_meta`` / primary ``plots`` from columnar capture.

    Capture already stores JSON-safe cells for common kinds; reuse those lists
    (no per-cell scan / ``list()`` copy) unless ``pack_dirty`` or the kind is
    unknown. Incomplete runs (timeout) slice pre-sized columns to *bars_done*.
    """
    series_map: dict[str, list[Any]] = {}
    plot_meta: dict[str, dict[str, Any]] = {}
    max_plots = len(value_cols)
    if max_plots == 0:
        return series_map, plot_meta, []

    for pi in range(max_plots):
        m0 = meta_list[pi] if pi < len(meta_list) else {}
        if m0.get("ohlc_component"):
            continue  # consumed by its parent candle/bar entry
        # Capture meta titles are already str (or missing). Avoid str() + intern
        # churn when the same interned title is reused across warm re-runs.
        raw_title = m0.get("title")
        orig_title: str | None
        if raw_title is None or raw_title == "":
            title = f"plot_{pi}"
            orig_title = None
        elif type(raw_title) is str:
            title = raw_title
            orig_title = raw_title
        else:
            title = str(raw_title)
            orig_title = title
        color = m0.get("color")
        if color is not None and type(color) is not str:
            color = _color_str(color)
        elif color == "":
            color = None
        linewidth = int(m0.get("linewidth") or 1)
        kind_raw = m0.get("kind") or m0.get("type") or "plot"
        kind = kind_raw if type(kind_raw) is str else str(kind_raw)
        style = m0.get("style")
        if style is not None:
            style = style if type(style) is str else str(style)
            if style == "":
                style = None
        linestyle = m0.get("linestyle")
        if linestyle is not None and type(linestyle) is not str:
            linestyle = str(linestyle)
        location = m0.get("location")
        if location is not None:
            location = location if type(location) is str else str(location)
            if location == "":
                location = None
        text = m0.get("text")
        if text is not None:
            text = text if type(text) is str else str(text)
            if text == "":
                text = None
        char = m0.get("char")
        if char is not None:
            char = char if type(char) is str else str(char)
            if char == "":
                char = None

        if title in series_map:
            base = title
            suffix = 2
            title = f"{base}_{suffix}"
            while title in series_map:
                suffix += 1
                title = f"{base}_{suffix}"
        if type(title) is str:
            title = intern(title)

        raw_col = value_cols[pi]
        n = bars_done if bars_done > 0 else len(raw_col)
        if n < len(raw_col):
            raw_col = raw_col[:n]
        # Reuse capture lists when cells are already JSON-safe.
        if kind in _PACK_READY_KINDS and not (pack_dirty and kind in ("plot", "hline")):
            values = raw_col
        else:
            values = [_json_plot_value(v, kind) for v in raw_col]
        if kind == "hline":
            values = _hline_fill_constant(values)
        series_map[title] = values
        meta_entry: dict[str, Any] = {
            "title": title,
            "color": color,
            "linewidth": linewidth,
            "index": pi,
            "kind": kind,
        }
        if style is not None:
            meta_entry["style"] = style
        if linestyle is not None:
            meta_entry["linestyle"] = linestyle
        if location is not None:
            meta_entry["location"] = location
        if text is not None:
            meta_entry["text"] = text
        if char is not None:
            meta_entry["char"] = char
        size = m0.get("size", m0.get("text_size"))
        if size is not None and size != "":
            meta_entry["size"] = size
            meta_entry["text_size"] = size
        if orig_title and orig_title != title:
            meta_entry["orig_title"] = orig_title
        if kind == "fill":
            used_edges: set[str] = set()
            for ref_key in ("plot1", "plot2"):
                key = _fill_edge_series_key(series_map, plot_meta, m0.get(ref_key), used_edges)
                if key:
                    meta_entry[ref_key] = key
                    used_edges.add(key)
        if kind == "hline":
            price_val = next((v for v in values if v is not None), None)
            if price_val is not None:
                try:
                    meta_entry["price"] = float(price_val)
                except (TypeError, ValueError):
                    meta_entry["price"] = price_val
        display = m0.get("display")
        if display is not None and display != "":
            meta_entry["display"] = display
        for key in ("offset", "show_last"):
            wv = m0.get(key)
            if isinstance(wv, (int, float)) and not isinstance(wv, bool):
                meta_entry[key] = int(wv)
        for key in ("trackprice", "join", "editable"):
            wv = m0.get(key)
            if isinstance(wv, bool):
                meta_entry[key] = wv
        wv = m0.get("histbase")
        if isinstance(wv, (int, float)) and not isinstance(wv, bool):
            try:
                meta_entry["histbase"] = float(wv)
            except (TypeError, ValueError) as _exc:
                _swallow(_exc)
        if kind in ("plotcandle", "plotbar"):
            for cparam in ("wickcolor", "bordercolor"):
                cv = m0.get(cparam)
                if isinstance(cv, str) and cv:
                    meta_entry[cparam] = cv
            meta_entry["close"] = title
            for off, ckey in ((1, "open"), (2, "high"), (3, "low")):
                cj = pi + off
                if cj >= max_plots:
                    break
                cm = meta_list[cj] if cj < len(meta_list) else {}
                if not cm.get("ohlc_component"):
                    break
                raw_c = value_cols[cj]
                cn = bars_done if bars_done > 0 else len(raw_c)
                if cn < len(raw_c):
                    raw_c = raw_c[:cn]
                cname = f"{title}.{ckey}"
                series_map[cname] = [_json_plot_value(v, "plot") for v in raw_c]
                meta_entry[ckey] = cname
        plot_meta[title] = meta_entry

    final_series = next(iter(series_map.values()), [])
    return series_map, plot_meta, final_series


def _series_values_jsonable(values: Any) -> list[Any]:
    """Convert a plot series (list / numpy) to JSON-safe list of floats|null.

    Hot path for ``mode=compile`` host wrap: numpy float64 arrays from
    ``CompiledScript.run``. Prefer C-level ``tolist()`` then sparse None fix
    for non-finite samples (warm-up ``na``) — much faster than per-element
    ``math.isnan`` / ``math.isinf`` in pure Python.
    """
    if values is None:
        return []
    try:
        import numpy as np

        if isinstance(values, np.ndarray):
            kind = values.dtype.kind
            if kind in "f":
                arr = np.asarray(values, dtype=np.float64).ravel()
                n = int(arr.size)
                if n == 0:
                    return []
                finite = np.isfinite(arr)
                if bool(finite.all()):
                    return arr.tolist()
                # tolist keeps nan/inf as float; patch only non-finite slots
                out: list[Any] = arr.tolist()
                # Sparse bad indices (warm-up head) vs dense: both beat pure-Python loop
                bad = np.flatnonzero(~finite)
                for i in bad:
                    out[int(i)] = None
                return out
            if kind in "iu":
                # Integers are always finite → direct list of floats for JSON
                return np.asarray(values, dtype=np.float64).ravel().tolist()
            if kind == "b":
                return [bool(x) for x in values.ravel()]
            # object / other: fall through via tolist
            values = values.tolist()
    except Exception as _exc:
        _swallow(_exc)
    if hasattr(values, "tolist") and not isinstance(values, (list, tuple)):
        try:
            values = values.tolist()
        except Exception:
            return []
    if not isinstance(values, (list, tuple)):
        return []
    out_list: list[Any] = []
    append = out_list.append
    for x in values:
        if x is None:
            append(None)
        elif isinstance(x, bool):
            append(x)
        elif isinstance(x, (int, float)):
            fx = float(x)
            if math.isnan(fx) or math.isinf(fx):
                append(None)
            else:
                append(fx)
        elif hasattr(x, "item") and not isinstance(x, (str, bytes)):
            append(_json_safe_number(x))
        else:
            # Keep non-numeric as-is only if already JSON-friendly
            append(x if isinstance(x, (str, dict, list)) else None)
    return out_list


# Pack cache for warm re-runs of the same bar list (bench / re-eval).
# Keyed by id(list); entry stores (list identity, cheap fingerprint, packed).
# Fingerprint = (n, first.time, last.time, first.close, last.close) so in-place
# mutation of ends invalidates; full middle edits still rare for this host path.
# Packed tuple: (open, high, low, close, volume, time) as float64 arrays.
_OHLCV_PACK_CACHE: dict[int, tuple[Any, tuple, tuple[Any, Any, Any, Any, Any, Any]]] = {}
_OHLCV_PACK_CACHE_MAX = 8
# Parallel cache of Python float lists for interpret (same identity + fingerprint).
# Compile path asarrays from this so a warm interpret+compile pair packs once.
_OHLCV_LIST_CACHE: dict[
    int, tuple[Any, tuple, tuple[list[float], list[float], list[float], list[float], list[float], list[float]]]
] = {}
_OHLCV_LIST_CACHE_MAX = 8

# Byte-bounding: entries pin the caller's full OHLCV dict list (a 5MB JSON
# payload → tens of MB of rows), so cap tracked bars, not just entries —
# otherwise memory grows with payload size on server deployments.
_OHLCV_CACHE_MAX_BARS_DEFAULT = 2_000_000


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            value = int(raw)
            if value >= 0:
                return value
        except ValueError as _exc:
            _swallow(_exc)
    return default


def _ohlcv_cache_total_bars(cache: dict[int, tuple[Any, tuple, Any]]) -> int:
    total = 0
    for entry in cache.values():
        fp = entry[1]
        if fp and isinstance(fp[0], int):
            total += fp[0]
    return total


def _ohlcv_cache_insert(
    cache: dict[int, tuple[Any, tuple, Any]],
    oid: int,
    entry: tuple[Any, tuple, Any],
    max_entries: int,
) -> None:
    """Insert into an OHLCV cache, enforcing entry and tracked-bar limits."""
    cache[oid] = entry
    max_bars = _env_int("PYNE_OHLCV_CACHE_MAX_BARS", _OHLCV_CACHE_MAX_BARS_DEFAULT)
    # Evict oldest-first while over either bound (never the fresh entry).
    while len(cache) > 1 and (len(cache) > max_entries or _ohlcv_cache_total_bars(cache) > max_bars):
        oldest = next(iter(cache))
        cache.pop(oldest, None)


# Synthetic bar-open spacing when host omits ``time`` (matches CompiledScript.run).
_SYNTHETIC_BAR_MS = 60_000.0

# Script declaration header for compile-path envelope (AXIS pane routing).
_SCRIPT_HEADER_RE = re.compile(
    r"(?m)^\s*(indicator|strategy|library|study)\s*\("
    r"\s*(?:\"([^\"]*)\"|'([^']*)')?",
)
_OVERLAY_KW_RE = re.compile(r"\boverlay\s*=\s*(true|false)\b", re.IGNORECASE)


def _ohlcv_pack_fingerprint(ohlcv_data: list[dict]) -> tuple:
    n = len(ohlcv_data)
    if n == 0:
        return (0,)
    first = ohlcv_data[0]
    last = ohlcv_data[-1]
    return (
        n,
        first.get("time"),
        last.get("time"),
        first.get("close"),
        last.get("close"),
    )


def _coerce_ohlc_cell(value: Any, default: float = 0.0) -> float:
    """Host OHLC cell → finite float (None / bad → ``default``; never silent na→0 in Pine)."""
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _coerce_volume_cell(value: Any) -> float:
    """Host volume cell. Missing/None/invalid → ``1.0`` (engine + compile default)."""
    if value is None:
        return 1.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 1.0


def _coerce_time_cell(raw: Any, bar_index: int) -> float:
    """Bar-open Unix ms. Missing/invalid → synthetic ``bar_index * 60_000``."""
    if raw is None:
        return float(bar_index) * _SYNTHETIC_BAR_MS
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(bar_index) * _SYNTHETIC_BAR_MS


def _pack_ohlcv_columns(
    ohlcv_data: list[dict],
) -> tuple[list[float], list[float], list[float], list[float], list[float], list[float]]:
    """Pack OHLCV dict rows into parallel Python float lists (open..volume, time).

    **Single host contract** for interpret bar columns and compile numpy arrays:

    - OHLC missing / ``None`` / non-numeric → ``0.0``
    - volume missing / ``None`` / non-numeric → ``1.0`` (not ``0.0``)
    - time missing / invalid → synthetic ``bar_index * 60_000``

    Do not diverge defaults between modes — packing-only drift is a host bug.
    """
    n = len(ohlcv_data)
    if n == 0:
        # Distinct lists: callers may extend columns independently (sessions).
        return [], [], [], [], [], []

    o_l: list[float] = []
    h_l: list[float] = []
    l_l: list[float] = []
    c_l: list[float] = []
    v_l: list[float] = []
    t_l: list[float] = []
    oa, ha, la, ca, va, ta = (
        o_l.append,
        h_l.append,
        l_l.append,
        c_l.append,
        v_l.append,
        t_l.append,
    )
    for i, b in enumerate(ohlcv_data):
        if not isinstance(b, dict):
            oa(0.0)
            ha(0.0)
            la(0.0)
            ca(0.0)
            va(1.0)
            ta(float(i) * _SYNTHETIC_BAR_MS)
            continue
        # Hot path: required OHLC keys (KeyError → safe defaults)
        try:
            o = b["open"]
            h = b["high"]
            l = b["low"]
            c = b["close"]
        except KeyError:
            o = b.get("open", 0.0)
            h = b.get("high", 0.0)
            l = b.get("low", 0.0)
            c = b.get("close", 0.0)
        oa(_coerce_ohlc_cell(o))
        ha(_coerce_ohlc_cell(h))
        la(_coerce_ohlc_cell(l))
        ca(_coerce_ohlc_cell(c))
        if "volume" in b:
            va(_coerce_volume_cell(b.get("volume")))
        else:
            va(1.0)
        ta(_coerce_time_cell(b.get("time"), i))
    return o_l, h_l, l_l, c_l, v_l, t_l


def _pack_ohlcv_columns_cached(
    ohlcv_data: list[dict],
) -> tuple[list[float], list[float], list[float], list[float], list[float], list[float]]:
    """Identity-cached Python columns from :func:`_pack_ohlcv_columns`.

    Interpret bar loop indexes these lists every bar. Warm re-eval of the
    same ``ohlcv_data`` object (bench / Pro re-run) skips the dict walk.
    """
    oid = id(ohlcv_data)
    fp = _ohlcv_pack_fingerprint(ohlcv_data)
    hit = _OHLCV_LIST_CACHE.get(oid)
    if hit is not None and hit[0] is ohlcv_data and hit[1] == fp:
        return hit[2]
    packed = _pack_ohlcv_columns(ohlcv_data)
    _ohlcv_cache_insert(_OHLCV_LIST_CACHE, oid, (ohlcv_data, fp, packed), _OHLCV_LIST_CACHE_MAX)
    return packed


def _ohlcv_dicts_to_arrays(ohlcv_data: list[dict]) -> tuple[Any, Any, Any, Any, Any]:
    """Pack OHLCV dict rows into float64 numpy arrays (shared host contract).

    Uses :func:`_pack_ohlcv_columns` then one ``asarray`` per column. Caches by
    list identity + fingerprint for warm re-runs (bench / re-eval same bars).
    Returns ``(open, high, low, close, volume)``; use :func:`_ohlcv_times_to_array`
    (or the shared pack cache entry) for ``time``.
    """
    packed6 = _ohlcv_pack_cached(ohlcv_data)
    return packed6[0], packed6[1], packed6[2], packed6[3], packed6[4]


def _ohlcv_times_to_array(ohlcv_data: list[dict]) -> Any:
    """Bar-open Unix ms for both modes (same synthetic fallback as interpret).

    Missing/invalid times fall back to synthetic ``bar_index * 60_000`` so
    length always matches OHLCV. Shares the OHLCV pack cache with volume packing.
    """
    return _ohlcv_pack_cached(ohlcv_data)[5]


def _ohlcv_pack_cached(
    ohlcv_data: list[dict],
) -> tuple[Any, Any, Any, Any, Any, Any]:
    """Identity-cached ``(o, h, l, c, v, t)`` float64 arrays."""
    import numpy as np

    oid = id(ohlcv_data)
    fp = _ohlcv_pack_fingerprint(ohlcv_data)
    hit = _OHLCV_PACK_CACHE.get(oid)
    if hit is not None and hit[0] is ohlcv_data and hit[1] == fp:
        return hit[2]

    o_l, h_l, l_l, c_l, v_l, t_l = _pack_ohlcv_columns_cached(ohlcv_data)
    if not o_l:
        z = np.empty(0, dtype=np.float64)
        packed = (z, z, z, z, z, z)
    else:
        packed = (
            np.asarray(o_l, dtype=np.float64),
            np.asarray(h_l, dtype=np.float64),
            np.asarray(l_l, dtype=np.float64),
            np.asarray(c_l, dtype=np.float64),
            np.asarray(v_l, dtype=np.float64),
            np.asarray(t_l, dtype=np.float64),
        )
    _ohlcv_cache_insert(_OHLCV_PACK_CACHE, oid, (ohlcv_data, fp, packed), _OHLCV_PACK_CACHE_MAX)
    return packed


def _host_extra_columns(
    ohlcv_data: list[dict],
    timeframe: Any,
    names: tuple[str, ...] | list[str],
) -> dict[str, Any]:
    """Build per-bar float64 host columns for the compile path.

    Mirrors interpret semantics so both backends agree:

    * ``aggressor_side`` — only on the ``1T`` timeframe; 1/2 per bar, NaN
      otherwise (no carry-forward).
    * ``bid`` / ``ask`` — the bar's value when the key is present (non-numeric
      or ``None`` resets to NaN), otherwise the last seen value (NaN before the
      first key), matching the host's ``self._bid`` / ``self._ask`` ingest.

    Only the names the compiled script actually reads are built.
    """
    import numpy as np

    wanted = set(names)
    if not wanted:
        return {}
    n = len(ohlcv_data)
    out: dict[str, Any] = {}
    if "aggressor_side" in wanted:
        aggressor = np.full(n, np.nan, dtype=np.float64)
        if str(timeframe or "").strip().upper() == "1T":
            for i, bar in enumerate(ohlcv_data):
                if isinstance(bar, dict):
                    raw = bar.get("aggressor_side")
                    if raw in (1, 2):
                        aggressor[i] = float(raw)
        out["aggressor_side"] = aggressor
    for name in ("bid", "ask"):
        if name not in wanted:
            continue
        col = np.full(n, np.nan, dtype=np.float64)
        last = float("nan")
        for i, bar in enumerate(ohlcv_data):
            if isinstance(bar, dict) and name in bar:
                raw = bar[name]
                if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                    last = float(raw)
                else:
                    last = float("nan")
            col[i] = last
        out[name] = col
    return out


def _parse_script_header_fields(source_code: str) -> dict[str, Any]:
    """Best-effort declaration fields for compile-path series envelope.

    Interpret reads ``evaluator._script_declaration`` after the bar loop.
    Compile never walks the AST for AXIS meta — parse title / type / overlay
    from the declaration line so both modes expose the same envelope keys.
    """
    script_type = "indicator"
    script_name = "plot"
    # Pine defaults: indicator overlay=false; strategy overlay=true.
    overlay = False
    src = source_code or ""
    m = _SCRIPT_HEADER_RE.search(src)
    if m:
        kind = (m.group(1) or "indicator").lower()
        if kind == "study":
            kind = "indicator"
        script_type = kind
        title = m.group(2) if m.group(2) is not None else m.group(3)
        if title is not None and str(title).strip():
            script_name = str(title).strip()
        overlay = kind == "strategy"
    om = _OVERLAY_KW_RE.search(src)
    if om:
        overlay = om.group(1).lower() == "true"
    return {
        "script_type": script_type,
        "script_name": script_name,
        "overlay": overlay,
    }


def _compile_plot_meta(json_series: dict[str, list[Any]]) -> dict[str, dict[str, Any]]:
    """Minimal ``plot_meta`` for compile mode (titles + index; style unknown)."""
    meta: dict[str, dict[str, Any]] = {}
    for i, title in enumerate(json_series.keys()):
        meta[title] = {
            "title": title,
            "color": None,
            "linewidth": 1,
            "index": i,
            "kind": "plot",
        }
    return meta


def _stamp_compile_plot_kinds(
    plot_meta: dict[str, dict[str, Any]],
    titles: list[str] | None,
    kinds: list[str] | None,
) -> None:
    """Overlay compiler plot kinds (hline/fill/…) onto compile plot_meta."""
    if not plot_meta or not titles:
        return
    kind_list = list(kinds or [])
    used: set[str] = set()
    for i, raw in enumerate(titles):
        kind = kind_list[i] if i < len(kind_list) else "plot"
        base = raw if isinstance(raw, str) and raw.strip() else f"plot_{i}"
        key = base
        suffix = 2
        while key in used:
            key = f"{base}_{suffix}"
            suffix += 1
        used.add(key)
        if not kind:
            continue
        entry = plot_meta.get(key)
        if entry is not None and entry.get("kind") in (None, "plot"):
            entry["kind"] = kind


def _stamp_compile_plot_attrs(
    plot_meta: dict[str, dict[str, Any]],
    attrs: list[dict[str, Any]] | None,
) -> None:
    """Overlay constant-folded plot attrs onto compile plot_meta.

    *attrs* is aligned with the compiler's uniquified plot titles (same order
    as :func:`_stamp_compile_plot_kinds`). Folded values replace the
    ``_compile_plot_meta`` placeholders (hardcoded ``linewidth: 1``) and add
    missing keys; identity fields (title/index/kind/color) are never touched.
    """
    if not plot_meta or not attrs:
        return
    # Positional walk — invariant: plot_meta keys are inserted in
    # json_series order, which mirrors compiled.plot_titles order (both follow
    # first plot()/hline()/fill() sighting), and *attrs* is aligned to that
    # same titles list by the engine. Reordering either side silently
    # misaligns attrs onto the wrong plot.
    for i, title in enumerate(plot_meta.keys()):
        if i >= len(attrs):
            break
        for k, v in attrs[i].items():
            if k in ("title", "index", "kind"):
                continue
            if k == "color" and plot_meta[title].get("color"):
                continue
            plot_meta[title][k] = v


def _stamp_compile_fill_edges(
    plot_meta: dict[str, dict[str, Any]],
    series_map: dict[str, list[Any]],
) -> None:
    """Resolve fill plot1/plot2 titles onto packed series keys (plot vs plot_2)."""
    if not plot_meta:
        return
    for entry in plot_meta.values():
        if entry.get("kind") != "fill":
            continue
        used: set[str] = set()
        e1 = _fill_edge_series_key(series_map, plot_meta, entry.get("plot1"), used)
        if e1:
            entry["plot1"] = e1
            used.add(e1)
        e2 = _fill_edge_series_key(series_map, plot_meta, entry.get("plot2"), used)
        if e2:
            entry["plot2"] = e2


def _backfill_plot_meta_from_drawings(
    plot_meta: dict[str, dict[str, Any]],
    drawings: list[dict[str, Any]] | None,
) -> None:
    """Backfill ``linestyle`` / ``color`` / ``price`` from ``__drawings`` into ``plot_meta``.

    The compile path ``plot_attrs`` are often empty (e.g. for hline/fill), so
    ``plot_meta`` only gets ``kind`` from ``_stamp_compile_plot_kinds``.  This
    function reads the first drawing per title and fills in missing visual attrs.
    """
    if not plot_meta or not drawings:
        return
    seen: set[str] = set()
    for d in drawings:
        if not isinstance(d, dict):
            continue
        title = d.get("title")
        if not title or title in seen:
            continue
        seen.add(title)
        entry = plot_meta.get(title)
        if entry is None:
            continue
        # Backfill only fields that are still missing / None.
        for key in ("linestyle", "color", "price", "linewidth"):
            if key in d and (entry.get(key) is None or key not in entry):
                entry[key] = d[key]


def _clear_pine_call_sites(tree: Any) -> None:
    """Drop evaluator-bound call-site caches from a shared AST tree.

    ``visit_Call`` stores ``_pine_call_site`` on AST nodes (bound handlers from
    the evaluator that first resolved the site). Package ``parse`` caches trees
    by source hash; without this clear, a second ``Runtime`` reuses the *first*
    evaluator's ``plot`` / ``ta.*`` handlers (empty plots / wrong state).
    """
    _scrub_pine_call_sites(tree)


def _discard_realtime_plot_tick(evaluator: Any) -> None:
    """Drop plot cells appended for an intermediate realtime tick on the same bar.

    Multi-tick realtime simulation re-visits the script without advancing
    ``_plot_bars_done``; intermediate ticks must not leave extra series cells.
    Pre-sized columns overwrite the same bar slot — only reset the capture index.
    """
    if int(getattr(evaluator, "_plot_n_bars", 0) or 0) > 0:
        try:
            evaluator._plot_capture_i = 0
        except Exception as _exc:
            _swallow(_exc, what="discard realtime plot tick")
        return
    n = int(getattr(evaluator, "_plot_capture_i", 0) or 0)
    cols = getattr(evaluator, "_plot_value_cols", None)
    if cols and n > 0:
        limit = n if n < len(cols) else len(cols)
        for j in range(limit):
            col = cols[j]
            if col:
                col.pop()
    try:
        evaluator._plot_capture_i = 0
    except Exception as _exc:
        _swallow(_exc, what="discard realtime plot tick")


def _copy_list_dict_level(value: Any) -> Any:
    """Copy a list/dict plus one extra inner list/dict level.

    Inner lists/dicts are new objects so ``outer[0].append(x)`` / nested
    ``map``-style mutations do not leak into the snapshot. Deeper nesting
    and non-list/dict values stay by reference (not a generic deepcopy).
    Unknown objects and copy failures return *value*. Never raises.
    """
    try:
        if isinstance(value, list):
            return [x[:] if isinstance(x, list) else (dict(x) if isinstance(x, dict) else x) for x in value]
        if isinstance(value, dict):
            return {
                k: v[:] if isinstance(v, list) else (dict(v) if isinstance(v, dict) else v) for k, v in value.items()
            }
    except Exception:
        return value
    return value


def _snapshot_nested_child(child: Any) -> Any:
    """Snapshot one nested value. Lists keep their object.

    Map/Matrix/UDT rollback writes into the existing object. A nested list
    used to be replaced with a copy, so a handle taken before the tick still
    saw the unconfirmed mutation. The element copy is detached so a reused
    bar-open snapshot stays pristine; deeper than this one level stays shared.
    """
    try:
        if isinstance(child, list):
            return ("list", child, child[:])
        if isinstance(child, dict):
            return ("dict", _copy_list_dict_level(child))
    except Exception:
        return ("value", child)
    return ("value", child)


def _restore_nested_child(node: Any) -> Any:
    """Write one nested snapshot node back. List nodes update the original list."""
    if not isinstance(node, tuple) or not node:
        return node
    kind = node[0]
    if kind == "list" and len(node) == 3 and isinstance(node[1], list) and isinstance(node[2], list):
        original, elements = node[1], node[2]
        # Copy again so a reused bar-open snapshot stays pristine.
        original[:] = _copy_list_dict_level(elements)
        return original
    if kind == "dict" and len(node) == 2 and isinstance(node[1], dict):
        return _copy_list_dict_level(node[1])
    if kind == "value" and len(node) == 2:
        return node[1]
    return node


def _copy_container_contents(value: Any) -> Any | None:
    """Contents snapshot of a mutable container, or ``None``.

    Lists/dicts copy one extra inner level. Nested lists keep their object
    (see :func:`_snapshot_nested_child`). Matrix/Map use ``copy_contents``
    when present. UDT instances snapshot ``.fields``. Unknown objects return
    ``None`` so identity restore is enough. Never raises.
    """
    try:
        if isinstance(value, list):
            return ("list", [_snapshot_nested_child(item) for item in value])
        if isinstance(value, dict):
            return ("dict", {key: _snapshot_nested_child(item) for key, item in value.items()})
        copy_fn = getattr(value, "copy_contents", None)
        if callable(copy_fn):
            return ("typed", copy_fn())
        fields = getattr(value, "fields", None)
        if isinstance(fields, dict) and getattr(value, "udt", None) is not None:
            return ("udt", dict(fields))
    except Exception as _exc:
        from pynescript.ast.evaluator.builtins.map import RealtimeSnapshotError

        if isinstance(_exc, RealtimeSnapshotError):
            # Cyclic containers cannot be snapshotted safely; do not skip the
            # snapshot silently (an unconfirmed tick would commit mutations).
            raise
        _swallow(_exc, what="copy container contents")
        return None
    return None


def _restore_container_contents(target: Any, snap: Any) -> None:
    """Write *snap* from :func:`_copy_container_contents` into *target* in place."""
    if not isinstance(snap, tuple) or len(snap) != 2:
        return
    kind, payload = snap
    try:
        if kind == "list":
            if isinstance(target, list) and isinstance(payload, list):
                target[:] = [_restore_nested_child(item) for item in payload]
            return
        if kind == "dict":
            if isinstance(target, dict) and isinstance(payload, dict):
                restored = {key: _restore_nested_child(item) for key, item in payload.items()}
                target.clear()
                target.update(restored)
            return
        if kind == "typed":
            restore_fn = getattr(target, "restore_contents", None)
            if callable(restore_fn):
                restore_fn(payload)
            return
        if kind == "udt":
            fields = getattr(target, "fields", None)
            if isinstance(fields, dict) and isinstance(payload, dict):
                fields.clear()
                fields.update(payload)
    except Exception as _exc:
        _swallow(_exc, what="restore container contents")
        return


def _snapshot_drawing_registry() -> dict[str, Any] | None:
    """Snapshot interpret DrawingRegistry lists and existing object fields.

    Unconfirmed realtime ticks re-execute the body; drawing setters mutate the
    same Line/Label/Box/... dataclass objects in place. Compile mode already
    truncates append-only ``__drawings`` events. This snapshot preserves object
    identity while allowing the registry to truncate new drawings and restore
    field mutations (set_xy/set_text/delete).
    """
    try:
        from pynescript.ast.evaluator.builtins.drawing import DrawingRegistry

        snap: dict[str, Any] = {}
        for name in ("lines", "boxes", "labels", "tables", "polylines", "linefills"):
            items = getattr(DrawingRegistry, name, None)
            if not isinstance(items, list):
                continue
            states: list[tuple[Any, dict[str, Any]]] = []
            for obj in items:
                fields = getattr(obj, "__dict__", None)
                if isinstance(fields, dict):
                    states.append((obj, dict(fields)))
            snap[name] = (len(items), states)
        return snap
    except Exception as _exc:
        _swallow(_exc, what="snapshot drawing registry")
        return None


def _restore_drawing_registry(snap: dict[str, Any] | None) -> None:
    """Restore drawing list lengths and in-place dataclass fields from a snapshot."""
    if not snap:
        return
    try:
        from pynescript.ast.evaluator.builtins.drawing import DrawingRegistry

        for name, payload in snap.items():
            if not isinstance(payload, tuple) or len(payload) != 2:
                continue
            length, states = payload
            items = getattr(DrawingRegistry, name, None)
            if not isinstance(items, list):
                continue
            del items[int(length) :]
            for obj, fields in states:
                target = getattr(obj, "__dict__", None)
                if isinstance(target, dict):
                    target.clear()
                    target.update(fields)
    except Exception as _exc:
        _swallow(_exc, what="restore drawing registry")


def _drop_newest_samples(hist: Any, extra: int) -> None:
    """Drop *extra* newest-first samples pushed by one unconfirmed tick.

    ``PineSeries`` history is a deque (``popleft``). The ring view has no
    ``popleft``; shortening its buffer length forgets the newest appends
    when the ring has not wrapped.
    """
    if extra <= 0:
        return
    popleft = getattr(hist, "popleft", None)
    if callable(popleft):
        for _ in range(extra):
            popleft()
        return
    buf = getattr(hist, "_buf", None)
    if buf is not None and hasattr(buf, "_len"):
        buf._len = max(0, int(buf._len) - extra)
        return
    if isinstance(hist, list):
        del hist[:extra]


def _restore_series_history(target: Any, meta: tuple[int, Any]) -> None:
    """Undo one tick's ``update`` push and ``set_current`` overwrite."""
    snap_len, snap0 = meta
    hist = getattr(target, "history", None)
    if hist is None:
        return
    try:
        extra = len(hist) - int(snap_len)
    except (TypeError, ValueError):
        return
    if extra > 0:
        _drop_newest_samples(hist, extra)
    if snap_len and hist:
        try:
            if hist[0] != snap0:
                hist[0] = snap0
        except (TypeError, IndexError, AttributeError) as _exc:
            _swallow(_exc, what="restore realtime series history")


def _restore_series_assign_map(evaluator: Any, snap: dict[str, Any]) -> None:
    """Put ``_series_assign_bar`` back, keeping ``varip`` stamps.

    A rolled-back ``var`` ``:=`` must not leave this bar stamped, or the
    confirmed tick ``set_current``s over the previous bar's slot. ``varip``
    keeps the stamp so the next tick does not push another sample.
    """
    snap_map = snap.get("series_assign")
    if not isinstance(snap_map, dict):
        return
    restored = dict(snap_map)
    varip_names = snap.get("varip_names") or set()
    live = getattr(evaluator, "_series_assign_bar", None)
    if isinstance(live, dict):
        for key, val in live.items():
            name = key[1] if isinstance(key, tuple) and len(key) >= 2 else key
            if name in varip_names:
                restored[key] = val
        live.clear()
        live.update(restored)
    else:
        evaluator._series_assign_bar = restored


def _snapshot_realtime_scope(evaluator: Any) -> dict[str, Any] | None:
    """Snapshot ``var`` scope before an intermediate realtime tick.

    Reference Pine re-executes forming bars per tick with non-``varip``
    state rolled back to the last confirmed bar. The snapshot holds context
    bindings (by reference), container contents (arrays / matrices /
    maps / UDT fields, with one extra list/dict nesting level),
    ``.current`` and the newest-first history length of series-like values,
    the series-assign map, and the ``var`` declaration set — everything
    :func:`_restore_realtime_scope` needs to undo one tick. ``varip`` names
    are recorded (not snapshotted) so they persist across ticks.
    Restore writes contents back into the same objects, including nested
    lists, so a caller holding the list does not keep a stale handle.
    Nested containers beyond one extra list/dict level plus Matrix/Map
    internals are not deep-copied.
    """
    ctx = getattr(evaluator, "context", None)
    if not isinstance(ctx, dict):
        return None
    try:
        bindings = dict(ctx)
    except Exception as _exc:
        _swallow(_exc, what="snapshot realtime scope bindings")
        return None
    varips = getattr(evaluator, "_varip_declarations", None)
    varip_names = set(varips) if varips else set()
    currents: dict[str, Any] = {}
    series_hist: dict[str, tuple[int, Any]] = {}
    containers: dict[str, Any] = {}
    for name, value in bindings.items():
        if name in varip_names:
            continue
        try:
            if hasattr(value, "update") and hasattr(value, "current") and hasattr(value, "history"):
                currents[name] = getattr(value, "current", None)
                hist = getattr(value, "history", None)
                if hist is not None:
                    hlen = len(hist)
                    series_hist[name] = (hlen, hist[0] if hlen else None)
        except Exception as _exc:
            _swallow(_exc)
        copied = _copy_container_contents(value)
        if copied is not None:
            containers[name] = copied
    declared = getattr(evaluator, "_var_declarations", None)
    once_fired = getattr(evaluator, "_once_fired", None)
    try:
        return {
            "bindings": bindings,
            "currents": currents,
            "containers": containers,
            "series_hist": series_hist,
            "series_assign": dict(getattr(evaluator, "_series_assign_bar", None) or {}),
            "varip_names": varip_names,
            "var_declarations": set(declared) if declared else set(),
            "once_fired": dict(once_fired) if isinstance(once_fired, dict) else {},
            "drawings": _snapshot_drawing_registry(),
        }
    except Exception as _exc:
        _swallow(_exc, what="snapshot realtime scope")
        return None


def _restore_realtime_scope(evaluator: Any, snap: dict[str, Any] | None) -> None:
    """Undo one intermediate realtime tick (see :func:`_snapshot_realtime_scope`).

    Restores ``var`` bindings, container contents, series ``.current``,
    and the newest-first history slot written by that tick. ``update``
    pushes are popped; ``set_current`` overwrites of ``history[0]`` are
    put back. The series-assign map is restored except for ``varip``
    names, so a confirmed tick that does not ``:=`` does not keep the
    unconfirmed sample and does not skip a later real write.
    ``varip`` names keep their post-tick values (reference persistence).
    Best-effort: never raises.
    """
    if not snap:
        return
    ctx = getattr(evaluator, "context", None)
    if not isinstance(ctx, dict):
        return
    before = snap.get("bindings") or {}
    varip_names = snap.get("varip_names") or set()
    try:
        for name in [k for k in ctx if k not in before]:
            if name in varip_names:
                continue
            try:
                del ctx[name]
            except Exception as _exc:
                _swallow(_exc, what="restore realtime scope")
        for name, value in before.items():
            if name in varip_names:
                continue
            try:
                if name not in ctx or ctx[name] is not value:
                    ctx[name] = value
            except Exception as _exc:
                _swallow(_exc, what="restore realtime scope")
        for name, contents in (snap.get("containers") or {}).items():
            if name in varip_names:
                continue
            try:
                _restore_container_contents(ctx.get(name), contents)
            except Exception as _exc:
                _swallow(_exc, what="restore realtime container contents")
        hist_meta = snap.get("series_hist") or {}
        for name, current in (snap.get("currents") or {}).items():
            target = ctx.get(name)
            try:
                if target is not None and hasattr(target, "update") and hasattr(target, "current"):
                    meta = hist_meta.get(name)
                    if meta is not None:
                        _restore_series_history(target, meta)
                    target.current = current
            except Exception as _exc:
                _swallow(_exc, what="restore realtime series current")
        try:
            _restore_series_assign_map(evaluator, snap)
        except Exception as _exc:
            _swallow(_exc, what="restore realtime series assign map")
    except Exception as _exc:
        _swallow(_exc)
    try:
        declared = getattr(evaluator, "_var_declarations", None)
        if isinstance(declared, set):
            declared.clear()
            declared.update(snap.get("var_declarations") or ())
    except Exception as _exc:
        _swallow(_exc, what="restore var declarations")
    try:
        fired = getattr(evaluator, "_once_fired", None)
        restored = snap.get("once_fired") or {}
        if isinstance(fired, dict):
            fired.clear()
            fired.update(restored)
        else:
            evaluator._once_fired = dict(restored)
    except Exception as _exc:
        _swallow(_exc, what="restore once-fired flags")
    try:
        _restore_drawing_registry(snap.get("drawings"))
    except Exception as _exc:
        _swallow(_exc, what="restore drawing registry")


def _copy_ta_value(value: Any) -> Any:
    """Deep-ish copy of one TA state slot (deque/list/dict/tuple/scalar).

    Incremental TA buckets hold ``deque`` windows (some with ``maxlen``),
    plain lists (seed buffers), nested dicts (supertrend high/low legs) and
    immutable scalars. Copy containers so a snapshot stays pristine while
    later ticks mutate live state; unknown objects fall back to reference
    (best-effort, never raises).
    """
    try:
        from collections import deque as _deque

        if isinstance(value, _deque):
            try:
                return _deque(list(value), maxlen=value.maxlen)
            except Exception:
                return _deque(list(value))
        if isinstance(value, list):
            return _copy_list_dict_level(value)
        if isinstance(value, dict):
            return {k: _copy_ta_value(v) for k, v in value.items()}
        if isinstance(value, tuple):
            return tuple(_copy_ta_value(v) for v in value)
    except Exception as _exc:
        _swallow(_exc)
    return value


def _snapshot_ta_state(evaluator: Any) -> tuple[Any, Any] | None:
    """Snapshot incremental TA buckets (``_ta_inc_state`` + ``_cross_state``).

    Intermediate realtime ticks push one sample per call site into these
    windows; without rollback the same bar is counted N times (e.g.
    ``ta.sma(close,3)`` on a 3-tick bar). Returns ``(ta, cross)`` copies or
    ``None`` when the evaluator exposes no TA state.
    """
    try:
        ta = getattr(evaluator, "_ta_inc_state", None)
        cross = getattr(evaluator, "_cross_state", None)
        counts = getattr(evaluator, "_ta_site_counts", None)
        if ta is None and cross is None and counts is None:
            return None
        ta_copy = {k: _copy_ta_value(v) for k, v in ta.items()} if ta else {}
        cross_copy = dict(cross) if cross else {}
        counts_copy = dict(counts) if counts else {}
        site_bar = getattr(evaluator, "_ta_site_bar", None)
        return (ta_copy, cross_copy, counts_copy, site_bar)
    except Exception as _exc:
        _swallow(_exc, what="snapshot TA state")
        return None


def _restore_ta_state(evaluator: Any, snap: tuple[Any, Any] | None) -> None:
    """Restore TA buckets from :func:`_snapshot_ta_state` (copy-on-restore).

    Copies out of the snapshot so one bar-open snapshot can serve many
    forming-bar ticks. Best-effort: never raises.
    """
    if not snap:
        return
    try:
        ta_copy, cross_copy = snap[0], snap[1]
        counts_copy = snap[2] if len(snap) > 2 else None
        site_bar = snap[3] if len(snap) > 3 else None
    except (TypeError, ValueError):
        return
    try:
        if ta_copy is not None:
            evaluator._ta_inc_state = {k: _copy_ta_value(v) for k, v in ta_copy.items()}
        if cross_copy is not None:
            evaluator._cross_state = dict(cross_copy)
        if counts_copy is not None:
            evaluator._ta_site_counts = dict(counts_copy)
            evaluator._ta_site_bar = site_bar
    except Exception as _exc:
        _swallow(_exc, what="restore TA state")


def _apply_feed_forming_bar(
    ohlcv_data: list,
    bar_index: int,
    evaluator: Any,
    data_feed: Any,
    symbol: str,
) -> tuple[float, float] | None:
    """Overwrite the forming bar from ``DataFeed.poll_ohlcv`` (sync).

    Returns the polled tick's ``(high, low)`` so the tick loops can apply the
    tick envelope after that tick's fills (D-03). Returns ``None`` when
    *data_feed* is missing, ``poll_ohlcv`` is absent, or the poll returns
    ``None`` / a malformed candle. Never raises; does not await (the bar loop
    stays sync).
    """
    if data_feed is None or not ohlcv_data:
        return None
    tf = "1m"
    ctx = getattr(evaluator, "context", None)
    try:
        period = ctx.get("timeframe.period") if ctx is not None else None
        if period:
            tf = str(period)
    except Exception as _exc:
        _swallow(_exc)
    try:
        from pynescript.util.datafeed import poll_forming_ohlcv
    except Exception as _exc:
        _swallow(_exc, what="import the forming-bar poller")
        return
    polled = poll_forming_ohlcv(data_feed, symbol or "", tf)
    if polled is None:
        return None
    ts, o, h, low, c, vol = polled
    ts = int(ts)
    try:
        bar = ohlcv_data[bar_index]
        if isinstance(bar, dict):
            bar["time"] = ts
            bar["open"] = o
            bar["high"] = h
            bar["low"] = low
            bar["close"] = c
            if vol is not None:
                bar["volume"] = vol
        else:
            ohlcv_data[bar_index] = {
                "time": ts,
                "open": o,
                "high": h,
                "low": low,
                "close": c,
                "volume": vol if vol is not None else 0.0,
            }
    except Exception as _exc:
        _swallow(_exc, what="write the forming bar into OHLCV")
        return None
    if ctx is None:
        return (float(h), float(low))

    def _set_current(name: str, value: Any) -> None:
        series = ctx.get(name)
        if series is None:
            return
        setter = getattr(series, "set_current", None)
        if callable(setter):
            try:
                setter(value)
                return
            except Exception as _exc:
                _swallow(_exc)
        try:
            series.current = value
            hist = getattr(series, "history", None)
            if hist:
                hist[0] = value
        except Exception as _exc:
            _swallow(_exc)

    _set_current("open", o)
    _set_current("high", h)
    _set_current("low", low)
    _set_current("close", c)
    if vol is not None:
        _set_current("volume", vol)
    _set_current("time", ts)
    try:
        if ctx.get("hl2") is not None:
            _set_current("hl2", (h + low) * 0.5)
        if ctx.get("hlc3") is not None:
            _set_current("hlc3", (h + low + c) / 3.0)
        if ctx.get("ohlc4") is not None:
            _set_current("ohlc4", (o + h + low + c) * 0.25)
    except Exception as _exc:
        _swallow(_exc)
    try:
        ctx.set_bar_time(ts)
    except Exception as _exc:
        _swallow(_exc)
    try:
        ctx["last_bar_time"] = ts
    except Exception as _exc:
        _swallow(_exc)
    sl = getattr(evaluator, "current_series", None)
    if isinstance(sl, dict):
        pairs = [("open", o), ("high", h), ("low", low), ("close", c)]
        if vol is not None:
            pairs.append(("volume", vol))
        for key, val in pairs:
            col = sl.get(key)
            try:
                if col:
                    col[-1] = val
            except Exception as _exc:
                _swallow(_exc, what="apply forming tick to plot columns")
    htf = getattr(evaluator, "_htf_full_ohlcv", None)
    if isinstance(htf, dict):
        packed = [("open", o), ("high", h), ("low", low), ("close", c), ("time", ts)]
        if vol is not None:
            packed.append(("volume", vol))
        for key, val in packed:
            col = htf.get(key)
            try:
                if col is not None:
                    col[bar_index] = val
            except Exception as _exc:
                _swallow(_exc, what="apply forming tick to plot columns")
    return (float(h), float(low))


def _ratchet_forming_trails(evaluator: Any, high: Any, low: Any) -> None:
    """Re-apply pending trail stops from forming-bar high/low (no fills).

    Broker snapshot/restore rolls trail fields back with fills; call this
    after ``poll_ohlcv`` and after each unconfirmed restore so the ratchet
    persists like ``varip``.
    """
    if high is None or low is None:
        return
    ratchet = getattr(evaluator, "ratchet_trails", None)
    if ratchet is None:
        return
    try:
        ratchet(high, low)
    except Exception as _exc:
        _swallow(_exc, what="ratchet forming-bar trails")


def _update_forming_trade_extremes(evaluator: Any, high: Any, low: Any) -> None:
    """Apply open-trade MAE/MFE from one tick's high/low (no fills).

    Broker snapshot/restore rolls per-trade ``max_drawdown`` / ``max_runup``
    back with fills; call this after the tick's pending fills and after each
    unconfirmed restore so tick extremes persist like ``varip``. The caller
    passes the polled tick envelope (D-03), not the aggregate bar envelope.
    """
    if high is None or low is None:
        return
    update = getattr(evaluator, "update_open_trade_extremes", None)
    if update is None:
        return
    try:
        update(high, low)
    except Exception as _exc:
        _swallow(_exc, what="update forming-bar trade extremes")


def _forming_hl(ohlcv_data: list, bar_index: int) -> tuple[Any, Any]:
    """Current forming-bar high/low, or ``(None, None)`` if missing."""
    try:
        bar = ohlcv_data[bar_index]
    except Exception:
        return None, None
    if not isinstance(bar, dict):
        return None, None
    return bar.get("high"), bar.get("low")


def _resolve_realtime_first(
    n_bars: int,
    *,
    realtime_ticks: int = 1,
    realtime_bars: int = 0,
    realtime_from_bar: int | None = None,
    realtime_last_bar: bool = False,
) -> tuple[int | None, int]:
    """Resolve a realtime window start (inclusive) + tick count.

    Precedence mirrors :meth:`Runtime.run`: ``realtime_from_bar`` >
    ``realtime_bars`` > last-bar-only flags. Returns ``(first, ticks)``
    with ``first=None`` for a purely historical run.
    """
    try:
        rt_ticks = int(realtime_ticks)
    except (TypeError, ValueError):
        rt_ticks = 1
    rt_ticks = max(rt_ticks, 1)
    try:
        rt_bars = int(realtime_bars)
    except (TypeError, ValueError):
        rt_bars = 0
    rt_bars = max(rt_bars, 0)
    if realtime_from_bar is not None:
        try:
            first = int(realtime_from_bar)
        except (TypeError, ValueError):
            first = 0
        first = max(first, 0)
        if first >= n_bars:
            return None, rt_ticks
        return first, rt_ticks
    if rt_bars > 0:
        return (n_bars - rt_bars if n_bars > rt_bars else 0), rt_ticks
    if bool(realtime_last_bar) or rt_ticks > 1:
        return (n_bars - 1 if n_bars > 0 else None), rt_ticks
    return None, rt_ticks


def _parse_script(source_code: str) -> Any:
    """Parse Pine source for Runtime (shared package-level AST cache).

    Caching and invalidation are owned by :func:`pynescript.ast.helper.parse`
    (``clear_parse_cache``, ``PYNE_PARSE_CACHE=0``). ``parse`` already scrubs
    bound call-site caches on every cache hit and a fresh parse is clean, so
    no extra full-tree walk is needed here (halves per-run AST overhead).
    """
    return parse(source_code, mode="exec")


class Syminfo:
    """Symbol information namespace for Pine Script builtins.

    Contains information about the current symbol like ticker, currency, etc.
    Added in Pine Script v5, with isin and current_contract added in 2025.
    """

    # Basic symbol info (existing)
    tickerid: str = "AAPL"
    currency: str = "USD"
    type: str = "stock"
    session: str = "regular"
    tick_size: float = 0.01
    pointvalue: float = 1.0
    mintick: float = 0.01
    description: str = "Apple Inc."
    strategy_type: str = "long"
    prefix: str = "NASDAQ"
    name: str = "AAPL"
    # Bare ticker without exchange (TV ``syminfo.ticker`` property)
    ticker: str = "AAPL"
    # Root of continuous futures / same as ticker for stocks
    root: str = "AAPL"
    # Exchange IANA timezone (TV ``syminfo.timezone``)
    timezone: str = "UTC"

    # November 2025: ISIN (International Securities Identification Number)
    isin: str = ""  # 12-character ISIN code, empty string if not available

    # July 2025: Current contract for continuous futures
    current_contract: str | None = None  # Ticker ID of underlying contract for continuous futures

    # November 2024: Minimum contract size
    mincontract: int = 1


class Chartinfo:
    """Chart information namespace for Pine Script builtins."""

    type: str = "candle"
    aggtype: str = "Standard"
    time: int = 0
    status: str = "regular"


class Timeframe:
    """Timeframe information namespace for Pine Script builtins.

    Attribute names match TradingView Pine: ``isdaily`` / ``ismonthly`` /
    ``isdwm`` (not ``is_daily``). Defaults assume a daily chart.
    """

    period: str = "D"  # e.g., "1D", "1H", "5"
    multiplier: int = 1
    isintraday: bool = False
    isdaily: bool = True
    isweekly: bool = False
    ismonthly: bool = False
    isseconds: bool = False
    isinseconds: bool = False
    isminutes: bool = False
    ishours: bool = False
    isdwm: bool = True
    current: str = "D"

    # November 2024: Main period from chart's main context
    main_period: str = "D"

    # Back-compat aliases
    is_daily: bool = True
    is_weekly: bool = False
    is_monthly: bool = False
    is_seconds: bool = False


def _chart_timeframe(period: str | None) -> Timeframe:
    """Chart ``timeframe`` namespace for *period* (``"15"``, ``"30S"``, ``"240"``, ``"D"``, …).

    ``None`` keeps the class defaults (a daily chart).
    """
    tf = Timeframe()
    p = "" if period is None else str(period).strip()
    if not p:
        return tf
    for key, value in _period_flags(p).items():
        setattr(tf, key, value)
    tf.current = tf.period
    tf.is_daily = tf.isdaily
    tf.is_weekly = tf.isweekly
    tf.is_monthly = tf.ismonthly
    tf.is_seconds = tf.isseconds
    return tf


def _timeframe_context(tf: Timeframe) -> dict[str, Any]:
    """Flat ``timeframe.*`` context keys (names.py exact-key fast path)."""
    return {
        "timeframe": tf,
        "timeframe.period": tf.period,
        "timeframe.main_period": tf.main_period,
        "timeframe.multiplier": tf.multiplier,
        "timeframe.isintraday": tf.isintraday,
        "timeframe.isdaily": tf.isdaily,
        "timeframe.isweekly": tf.isweekly,
        "timeframe.ismonthly": tf.ismonthly,
        "timeframe.isseconds": tf.isseconds,
        "timeframe.isinseconds": tf.isinseconds,
        "timeframe.isminutes": tf.isminutes,
        "timeframe.ishours": tf.ishours,
        "timeframe.isdwm": tf.isdwm,
    }


class Barstate:
    """Bar state information namespace for Pine Script builtins."""

    isfirst: bool = False
    islast: bool = False
    isnew: bool = True
    ishistory: bool = True
    isconfirmed: bool = True
    islastconfirmedhistory: bool = False
    isrealtime: bool = False
    iscomposite: bool = False


class Chart:
    """Chart namespace for Pine Script builtins.

    Pine uses ununderscored names (``is_heikinashi``); keep snake_case aliases
    for older hosts and bind both on instances.
    """

    fg_color: str = "#000000"
    bg_color: str = "#FFFFFF"
    resolution: str = "D"

    # Chart display mode (Python-style + Pine-style aliases)
    is_heikin_ashi: bool = False
    is_heikinashi: bool = False
    is_kagi: bool = False
    is_line_break: bool = False
    is_linebreak: bool = False
    is_point_figure: bool = False
    is_pointfigure: bool = False
    is_pnf: bool = False  # TV name for point-and-figure
    is_renko: bool = False
    is_range: bool = False
    is_standard: bool = True
    # Viewport (host may override; Runtime seeds from bar range)
    left_visible_bar_time: int | float = 0
    right_visible_bar_time: int | float = 0


class InterpretSession:
    """Persistent interpret bar-loop state for O(delta) appends.

    Created via :meth:`Runtime.create_session`. Holds the live
    ``CustomEvaluator``, ``PineSeries`` OHLCV wrappers, ``current_series``
    lists, TA incremental state, plot columns and strategy events across
    calls so new closed bars only pay ``visit(tree)`` for the delta.

    Streaming semantics: already-committed bars keep their values (like
    TradingView confirmed history). Scripts branching on
    ``barstate.islast`` will diverge from a full replay for the previously
    last bar — that bar was committed with ``islast=True``. Prefer
    ``islastconfirmedhistory`` / historical logic for append-parity, or
    re-run full ``Runtime.run`` when exact ``islast`` replay is required.

    Realtime windows (``realtime_ticks`` / ``realtime_bars`` /
    ``realtime_from_bar`` / ``realtime_last_bar``) are honored per batch:
    ``create_session`` resolves the window over the initial bars,
    ``append_bars`` over the appended batch. Intermediate ticks roll back
    ``var`` scope and incremental TA windows (``varip`` persists), matching
    :meth:`Runtime.run`. Windows do not span append boundaries — previously
    committed bars stay confirmed.

    Use :meth:`update_last_bar` for forming-bar tick updates on the current
    last bar (overwrites in place; ``var``, TA, and broker fills roll back
    per tick).
    """

    def __init__(
        self,
        runtime: Runtime,
        source_code: str,
        ohlcv_data: list[dict],
        data_feed=None,
        data_provider=None,
        inputs: dict | None = None,
        libraries: list[dict[str, Any]] | None = None,
        profiler: bool = False,
        realtime_ticks: int = 1,
        realtime_bars: int = 0,
        realtime_from_bar: int | None = None,
        realtime_last_bar: bool = False,
    ):
        self._runtime = runtime
        self._source = source_code
        self._profiler = profiler
        self._t_total0 = time.perf_counter()
        _clear_pine_logger()
        try:
            from pynescript.util.data import resolve_request_sources

            data_feed, data_provider = resolve_request_sources(
                data_feed=data_feed,
                data_provider=data_provider,
                chart_bars=list(ohlcv_data),
                symbol=getattr(runtime, "symbol", "CHART") or "CHART",
            )
        except Exception as _exc:
            _swallow(_exc)
        self._data_feed = data_feed
        self._data_provider = data_provider
        t_parse0 = time.perf_counter()
        self._tree = _parse_script(source_code)
        self._parse_ms = (time.perf_counter() - t_parse0) * 1000.0
        self._t_eval0 = time.perf_counter()
        _dbg(
            "InterpretSession init symbol=%s run_id=%s bars=%d source_chars=%d parse=%.2fms",
            getattr(runtime, "symbol", "?"),
            getattr(runtime, "_run_id", "?"),
            len(ohlcv_data or []),
            len(source_code or ""),
            self._parse_ms,
        )
        # Engine layer (``session.*``); the backend store counts ``sessions.*``.
        _stats.count("session.created")
        _stats.latency("session.parse", self._parse_ms / 1000.0)

        _cap_on = series_cap_enabled()
        _mbb_decl = parse_max_bars_back_from_source(source_code)
        _host_series_cap = resolve_series_cap(max_bars_back=_mbb_decl)
        _ps_hist = pineseries_history_length(series_cap=_host_series_cap)
        self._use_ring = series_ring_enabled()
        if self._use_ring:
            msg = "InterpretSession requires PYNE_SERIES_RING=0 (default list path)"
            raise ValueError(msg)

        self.open_series = make_pine_series(history_length=_ps_hist)
        self.high_series = make_pine_series(history_length=_ps_hist)
        self.low_series = make_pine_series(history_length=_ps_hist)
        self.close_series = make_pine_series(history_length=_ps_hist)
        self.volume_series = make_pine_series(history_length=_ps_hist)
        self.hl2_series = make_pine_series(history_length=_ps_hist)
        self.hlc3_series = make_pine_series(history_length=_ps_hist)
        self.ohlc4_series = make_pine_series(history_length=_ps_hist)
        self.tr_series = make_pine_series(history_length=_ps_hist)
        self.time_series = make_pine_series(history_length=_ps_hist)
        self.time_close_series = make_pine_series(history_length=_ps_hist)

        tf = _chart_timeframe(getattr(runtime, "timeframe", None))
        barstate = Barstate()
        self._barstate = barstate
        context: LazyCalendarContext = LazyCalendarContext(
            {
                "open": self.open_series,
                "high": self.high_series,
                "low": self.low_series,
                "close": self.close_series,
                "volume": self.volume_series,
                "hl2": self.hl2_series,
                "hlc3": self.hlc3_series,
                "ohlc4": self.ohlc4_series,
                "tr": self.tr_series,
                "syminfo": runtime._syminfo,
                "barstate": barstate,
                "chart": runtime._make_chart(ohlcv_data),
                **_timeframe_context(tf),
                "bar_index": 0,
                "time": self.time_series,
                "time_close": self.time_close_series,
                "last_bar_index": max(0, len(ohlcv_data) - 1),
                "last_bar_time": 0,
            }
        )
        self.context = context
        evaluator = CustomEvaluator(context=context, data_feed=data_feed, data_provider=data_provider)
        self.evaluator = evaluator
        evaluator.reset_var_declarations()
        for lib in libraries or []:
            if not isinstance(lib, dict):
                continue
            ns = str(lib.get("namespace") or "")
            name = str(lib.get("name") or "")
            src = str(lib.get("source") or "")
            try:
                ver = int(lib.get("version") or 1)
            except (TypeError, ValueError):
                ver = 1
            if ns and name and src:
                try:
                    evaluator.register_library_source(ns, name, ver, src)
                except Exception as _exc:
                    _swallow(_exc, what="register library source")
        if inputs and isinstance(inputs, dict):
            try:
                evaluator._input_overrides = dict(inputs)  # type: ignore[attr-defined]
            except (AttributeError, TypeError, ValueError) as _exc:
                _swallow(_exc, what="apply input overrides")
        try:
            evaluator._input_declarations = []  # type: ignore[attr-defined]
        except (AttributeError, TypeError) as _exc:
            _swallow(_exc, what="reset input declarations")
        if profiler:
            try:
                evaluator._pine_line_profile = {}  # type: ignore[attr-defined]
            except (AttributeError, TypeError) as _exc:
                _swallow(_exc, what="reset line profile")
        light_plots = _env_truthy("PYNE_LIGHT_PLOTS")
        evaluator._pine_light_plots = light_plots  # type: ignore[attr-defined]
        if light_plots:
            evaluator._pine_need_plot_ids = False  # type: ignore[attr-defined]
        else:
            evaluator._pine_need_plot_ids = bool(_FILL_CALL_RE.search(source_code))  # type: ignore[attr-defined]
        self._light_plots = light_plots

        self._series_lists: dict[str, list] = {
            "open": [],
            "high": [],
            "low": [],
            "close": [],
            "volume": [],
            "hl2": [],
            "hlc3": [],
            "ohlc4": [],
            "tr": [],
        }
        evaluator.current_series = self._series_lists
        try:
            from pynescript.ast.evaluator.builtins.drawing import DrawingRegistry

            DrawingRegistry.reset()
        except Exception as _exc:
            _swallow(_exc, what="reset drawing registry")
        clear_alerts = getattr(evaluator, "clear_alerts", None)
        if callable(clear_alerts):
            try:
                clear_alerts()
            except Exception as _exc:
                _swallow(_exc, what="clear alert buffers")

        self._all_events: list[dict] = []
        self.script_id = hashlib.sha256(source_code.encode("utf-8")).hexdigest()[:16]
        self.run_id = runtime._run_id

        self._ohlcv_data: list[dict] = list(ohlcv_data)
        col_open, col_high, col_low, col_close, col_vol, col_time = _pack_ohlcv_columns(ohlcv_data)
        self._col_open = col_open
        self._col_high = col_high
        self._col_low = col_low
        self._col_close = col_close
        self._col_vol = col_vol
        self._col_time = col_time
        try:
            evaluator._htf_full_ohlcv = {  # type: ignore[attr-defined]
                "open": col_open,
                "high": col_high,
                "low": col_low,
                "close": col_close,
                "volume": col_vol,
                "time": col_time,
            }
        except Exception as _exc:
            _swallow(_exc)
        # Keep the chart provider on the live bar list so append/tick are visible.
        try:
            prov = self._data_provider
            if prov is not None and hasattr(prov, "_bars"):
                prov._bars = self._ohlcv_data
        except Exception as _exc:
            _swallow(_exc, what="bind provider bars")
        if col_time:
            context["last_bar_time"] = col_time[-1]
            try:
                chart = context.get("chart")
                if chart is not None:
                    chart.left_visible_bar_time = int(col_time[0])
                    chart.right_visible_bar_time = int(col_time[-1])
            except Exception as _exc:
                _swallow(_exc, what="stamp chart right-visible bar time")

        # Derived host series must also see library bodies: a library can
        # reference hl2/hlc3/... with no trace in the consumer source.
        scan_src = _scan_text_with_libraries(source_code, libraries)
        need_src_input = bool(_INPUT_SOURCE_RE.search(scan_src))
        self._need_hl2 = need_src_input or bool(_HL2_RE.search(scan_src)) or bool(_AO_RE.search(scan_src))
        self._need_hlc3 = need_src_input or bool(_HLC3_RE.search(scan_src)) or bool(_VWAP_RE.search(scan_src))
        self._need_ohlc4 = need_src_input or bool(_OHLC4_RE.search(scan_src))
        self._need_tr = need_src_input or bool(_TR_RE.search(scan_src))
        self._need_time_close = bool(_TIME_CLOSE_RE.search(scan_src))
        self._need_strategy = bool(_STRATEGY_NAME_RE.search(source_code))
        self._need_alerts = bool(_ALERT_CALL_RE.search(source_code))
        self._need_cross = "crossover" in source_code or "crossunder" in source_code or "ta.cross(" in source_code

        _ev_series_max = int(getattr(evaluator, "_SERIES_MAX", 256) or 256)
        series_cap = resolve_series_cap(series_max=_ev_series_max, max_bars_back=_mbb_decl)
        if series_cap < _host_series_cap:
            series_cap = max(series_cap, _host_series_cap)
        self._series_cap = series_cap
        self._do_series_cap = _cap_on
        self._series_trim_limit = series_cap_limit(series_cap) if _cap_on else 0
        self._hist_n = 0
        self._series_list_refs = self._build_series_refs()
        try:
            evaluator._pine_series_cap = series_cap  # type: ignore[attr-defined]
            evaluator._pine_series_cap_enabled = self._do_series_cap  # type: ignore[attr-defined]
        except Exception as _exc:
            _swallow(_exc)

        evaluator._plot_n_bars = len(ohlcv_data)  # type: ignore[attr-defined]
        barstate.isnew = True
        barstate.ishistory = True
        barstate.isconfirmed = True
        barstate.isrealtime = False
        self._set_defs_locked = True
        self._prev_close_f: float | None = None
        self._n_bars = 0
        # Bar-open rollback state for the current last bar (update_last_bar).
        # Captured before the last bar's first visit; refreshed on append.
        self._last_open_var_snap: dict[str, Any] | None = None
        self._last_open_ta_snap: tuple[Any, Any] | None = None
        self._last_open_broker_snap: dict[str, Any] | None = None
        self._last_open_event_len = 0
        self._last_open_alert_len = 0
        self._last_open_cond_len = 0
        self._last_bar_unconfirmed = False
        self._error_result: dict[str, Any] | None = None

        if ohlcv_data:
            rt_first, rt_ticks = _resolve_realtime_first(
                len(ohlcv_data),
                realtime_ticks=realtime_ticks,
                realtime_bars=realtime_bars,
                realtime_from_bar=realtime_from_bar,
                realtime_last_bar=realtime_last_bar,
            )
            self._run_batch(0, rt_first=rt_first, rt_ticks=rt_ticks)

    def _build_series_refs(self) -> tuple:
        refs = [
            self._series_lists["open"],
            self._series_lists["high"],
            self._series_lists["low"],
            self._series_lists["close"],
            self._series_lists["volume"],
        ]
        if self._need_tr:
            refs.append(self._series_lists["tr"])
        if self._need_hl2:
            refs.append(self._series_lists["hl2"])
        if self._need_hlc3:
            refs.append(self._series_lists["hlc3"])
        if self._need_ohlc4:
            refs.append(self._series_lists["ohlc4"])
        return tuple(refs)

    @property
    def bar_count(self) -> int:
        """Number of bars committed in this session."""
        return self._n_bars

    def _run_batch(self, start: int, rt_first: int | None = None, rt_ticks: int = 1) -> None:
        ev = self.evaluator
        ctx = self.context
        barstate = self._barstate
        tree = self._tree
        visit = ev.visit
        reset_plots = ev.reset_plots
        finish_bar_plots = ev.finish_bar_plots
        strategy_state = ev._strategy_state
        pending_orders = strategy_state.pending_orders
        strategy_events = strategy_state._events
        process_pending = getattr(ev, "process_pending_orders", None)
        snapshot_bar = getattr(strategy_state, "snapshot_bar_series", None) if self._need_strategy else None
        n_total = len(self._col_open)
        last_bar_i = n_total - 1
        ctx["last_bar_index"] = last_bar_i
        if self._col_time:
            ctx["last_bar_time"] = self._col_time[-1]
        rt_enabled = rt_first is not None

        # Debug-only: one timer for the whole batch. ``_dbg_on()`` is a single
        # cached env lookup, so the disabled path pays ~nothing.
        _dbg_batch = _dbg_on()
        if _dbg_batch:
            _dbg(
                "bar-loop start run_id=%s session=%s start=%d end=%d bars=%d "
                "realtime=%s rt_first=%s rt_ticks=%d total_bars=%d",
                self.run_id,
                id(self),
                start,
                n_total,
                max(0, n_total - start),
                rt_enabled,
                rt_first,
                rt_ticks,
                n_total,
            )
        _dbg_t0 = time.perf_counter() if _dbg_batch else 0.0

        sl_open = self._series_lists["open"]
        sl_high = self._series_lists["high"]
        sl_low = self._series_lists["low"]
        sl_close = self._series_lists["close"]
        sl_vol = self._series_lists["volume"]
        sl_hl2 = self._series_lists["hl2"]
        sl_hlc3 = self._series_lists["hlc3"]
        sl_ohlc4 = self._series_lists["ohlc4"]
        sl_tr = self._series_lists["tr"]

        open_al = self.open_series.history.appendleft
        high_al = self.high_series.history.appendleft
        low_al = self.low_series.history.appendleft
        close_al = self.close_series.history.appendleft
        volume_al = self.volume_series.history.appendleft
        time_al = self.time_series.history.appendleft
        hl2_al = self.hl2_series.history.appendleft if self._need_hl2 else None
        hlc3_al = self.hlc3_series.history.appendleft if self._need_hlc3 else None
        ohlc4_al = self.ohlc4_series.history.appendleft if self._need_ohlc4 else None
        tr_al = self.tr_series.history.appendleft if self._need_tr else None
        time_close_al = self.time_close_series.history.appendleft if self._need_time_close else None

        do_cap = self._do_series_cap and n_total > self._series_trim_limit
        for bar_index in range(start, n_total):
            o = self._col_open[bar_index]
            h = self._col_high[bar_index]
            low = self._col_low[bar_index]
            c = self._col_close[bar_index]
            v = self._col_vol[bar_index]
            self.open_series.current = o
            open_al(o)
            self.high_series.current = h
            high_al(h)
            self.low_series.current = low
            low_al(low)
            self.close_series.current = c
            close_al(c)
            self.volume_series.current = v
            volume_al(v)
            if self._need_hl2:
                hl2_val = (h + low) * 0.5
                self.hl2_series.current = hl2_val
                hl2_al(hl2_val)
                sl_hl2.append(hl2_val)
            if self._need_hlc3:
                hlc3_val = (h + low + c) / 3.0
                self.hlc3_series.current = hlc3_val
                hlc3_al(hlc3_val)
                sl_hlc3.append(hlc3_val)
            if self._need_ohlc4:
                ohlc4_val = (self._col_open[bar_index] + h + low + c) * 0.25
                self.ohlc4_series.current = ohlc4_val
                ohlc4_al(ohlc4_val)
                sl_ohlc4.append(ohlc4_val)
            if self._need_tr:
                if self._prev_close_f is None:
                    tr_val = h - low
                else:
                    tr_val = max(h - low, abs(h - self._prev_close_f), abs(low - self._prev_close_f))
                self._prev_close_f = c
                self.tr_series.current = tr_val
                tr_al(tr_val)
                sl_tr.append(tr_val)
            elif self._prev_close_f is None:
                # Keep TR seed aligned even when tr is unused (matches host loop).
                self._prev_close_f = c
            sl_open.append(o)
            sl_high.append(h)
            sl_low.append(low)
            sl_close.append(c)
            sl_vol.append(v)
            if do_cap:
                self._hist_n += 1
                if self._hist_n > self._series_trim_limit:
                    self._hist_n = trim_series_lists(
                        self._series_list_refs,
                        keep=self._series_cap,
                        length_hint=self._hist_n,
                    )
            bar_time = self._col_time[bar_index]
            ctx["bar_index"] = bar_index
            self.time_series.current = bar_time
            time_al(bar_time)
            if self._need_time_close:
                if bar_index < last_bar_i:
                    time_close = self._col_time[bar_index + 1] or bar_time
                else:
                    time_close = int(bar_time) + 86_400_000
                self.time_close_series.current = time_close
                time_close_al(time_close)
            ctx.set_bar_time(bar_time)
            is_last = bar_index == last_bar_i
            barstate.isfirst = bar_index == 0
            barstate.islast = is_last
            if rt_enabled:
                bar_rt = bar_index >= rt_first  # type: ignore[operator]
                n_ticks = rt_ticks if bar_rt else 1
            else:
                bar_rt = False
                n_ticks = 1
            if not bar_rt:
                barstate.isnew = True
                barstate.ishistory = True
                barstate.isconfirmed = True
                barstate.isrealtime = False
                barstate.islastconfirmedhistory = is_last
            # Historical bars: match the compile broker's begin_bar leg-extreme
            # update (before pending fills) so a held trade accumulates bar
            # high/low instead of keeping 0.0/0.0. Realtime ticks handle their
            # own envelopes in the tick loop.
            if self._need_strategy and not bar_rt:
                ev.update_open_trade_extremes(h, low)
            if process_pending is not None and pending_orders:
                try:
                    process_pending(open_=o, high=h, low=low, close=c)
                    # Bar-start fills record events before the per-tick
                    # ``strategy_events.clear()`` — drain them now so they
                    # survive (rollback still trims via _last_open_event_len).
                    if self._need_strategy:
                        for e in strategy_state.drain_events():
                            d = e.to_dict()
                            d["script_id"] = self.script_id
                            d["run_id"] = self.run_id
                            self._all_events.append(d)
                except Exception as e:
                    self._error_result = _error_payload(
                        _format_exc_message(
                            f"Order fill error at bar {bar_time} (index {bar_index})",
                            e,
                        ),
                        kind=ERROR_KIND_ORDER,
                        exc=e,
                        bar_index=bar_index,
                        bar_time=bar_time,
                    )
                    _dbg(
                        "bar-loop aborted (order fill) run_id=%s bar_index=%d bar_time=%s after %d bar(s)",
                        self.run_id,
                        bar_index,
                        bar_time,
                        bar_index - start,
                    )
                    _stats.count("interpret.errors", dim="order_fill")
                    return
            # Historical bars: the compile broker applies the bar's extremes
            # again when a fill opens a leg (_update_leg_extremes at leg open),
            # so match that for entries created by this bar-start fill.
            if self._need_strategy and not bar_rt:
                ev.update_open_trade_extremes(h, low)
            # Bar-open rollback state for the session's current last bar.
            # update_last_bar restores var scope + TA windows + broker to
            # these so a forming bar re-tick starts from bar-open (varip persists).
            if is_last:
                self._last_open_var_snap = _snapshot_realtime_scope(ev)
                self._last_open_ta_snap = _snapshot_ta_state(ev)
                self._last_open_broker_snap = strategy_state.snapshot() if self._need_strategy else None
                self._last_open_event_len = len(self._all_events)
                try:
                    self._last_open_alert_len = len(getattr(ev, "_triggered_alerts", None) or [])
                    self._last_open_cond_len = len(getattr(ev, "_alert_conditions", None) or [])
                except Exception as _exc:
                    _swallow(_exc, what="record alert buffer lengths")
            # Intermediate ticks all start from the same confirmed bar-open
            # state; snapshot var scope + TA windows once per bar instead of
            # deep-copying every TA bucket before each tick. Broker state is
            # still snapshotted per tick because the pre-tick ratchet/extremes
            # updates depend on that tick's OHLC envelope.
            if bar_rt and n_ticks > 1:
                # The last bar already snapshotted at bar-open; reuse it.
                rt_snap = (
                    self._last_open_var_snap
                    if is_last and self._last_open_var_snap is not None
                    else _snapshot_realtime_scope(ev)
                )
                ta_snap = (
                    self._last_open_ta_snap
                    if is_last and self._last_open_ta_snap is not None
                    else _snapshot_ta_state(ev)
                )
            else:
                rt_snap = None
                ta_snap = None
            for tick_i in range(n_ticks):
                tick_hl: tuple[float, float] | None = None
                if bar_rt:
                    tick_hl = _apply_feed_forming_bar(
                        self._ohlcv_data, bar_index, ev, self._data_feed, self._runtime.symbol
                    )
                    barstate.isrealtime = True
                    barstate.ishistory = False
                    barstate.isnew = tick_i == 0
                    barstate.isconfirmed = tick_i == n_ticks - 1
                    barstate.islastconfirmedhistory = False
                    if self._need_strategy:
                        fh, fl = _forming_hl(self._ohlcv_data, bar_index)
                        _ratchet_forming_trails(ev, fh, fl)
                        # D-03: trades already open at tick start see this tick
                        # before the fills, so a trade closed by the fill keeps
                        # the exit tick's envelope. Trades opened by the fill
                        # get it in the post-fill apply below.
                        eh, el = tick_hl if tick_hl is not None else (fh, fl)
                        if eh is not None and el is not None:
                            _update_forming_trade_extremes(ev, eh, el)
                tick_broker_snap = (
                    strategy_state.snapshot() if self._need_strategy and bar_rt and tick_i < n_ticks - 1 else None
                )
                reset_plots()
                if self._need_strategy and strategy_events:
                    strategy_events.clear()
                # Intra-bar tick path: pending limit/stop orders from earlier
                # bars are re-evaluated against each polled forming bar. The
                # per-tick broker snapshot above rolls unconfirmed fills back;
                # the confirmed tick commits and its events drain after the loop.
                if (
                    self._need_strategy
                    and bar_rt
                    and n_ticks > 1
                    and process_pending is not None
                    and strategy_state.pending_orders
                ):
                    forming = self._ohlcv_data[bar_index] if 0 <= bar_index < len(self._ohlcv_data) else None
                    if isinstance(forming, dict):
                        try:
                            process_pending(
                                open_=forming.get("open"),
                                high=forming.get("high"),
                                low=forming.get("low"),
                                close=forming.get("close"),
                            )
                        except Exception as e:
                            self._error_result = _error_payload(
                                _format_exc_message(
                                    f"Order fill error at bar {bar_time} (index {bar_index})",
                                    e,
                                ),
                                kind=ERROR_KIND_ORDER,
                                exc=e,
                                bar_index=bar_index,
                                bar_time=bar_time,
                            )
                            _stats.count("interpret.errors", dim="order_fill")
                            return
                # D-03 tick path: apply this tick's envelope after its fills so
                # a trade opened by the fill counts the fill tick's excursion
                # (the pre-fill apply above already covered trades that closed).
                if self._need_strategy and bar_rt:
                    eh, el = tick_hl if tick_hl is not None else _forming_hl(self._ohlcv_data, bar_index)
                    if eh is not None and el is not None:
                        _update_forming_trade_extremes(ev, eh, el)
                if self._need_cross:
                    ev._cross_call_i = 0  # type: ignore[attr-defined]
                ev._ta_call_i = 0  # type: ignore[attr-defined]
                ev._plot_call_i = 0  # type: ignore[attr-defined]
                _drop_as_series_cache(ev)
                try:
                    visit(tree)
                except Exception as e:
                    self._error_result = _error_payload(
                        _format_exc_message(
                            f"Runtime Error at bar {bar_time} (index {bar_index})",
                            e,
                        ),
                        kind=ERROR_KIND_RUNTIME,
                        exc=e,
                        bar_index=bar_index,
                        bar_time=bar_time,
                    )
                    _dbg(
                        "bar-loop aborted (runtime error) run_id=%s bar_index=%d bar_time=%s tick=%d/%d "
                        "after %d bar(s): %s",
                        self.run_id,
                        bar_index,
                        bar_time,
                        tick_i,
                        n_ticks,
                        bar_index - start,
                        e,
                    )
                    _stats.count("interpret.errors", dim="runtime")
                    return
                if tick_i < n_ticks - 1:
                    _restore_realtime_scope(ev, rt_snap)
                    _restore_ta_state(ev, ta_snap)
                    if tick_broker_snap is not None:
                        strategy_state.restore(tick_broker_snap)
                        fh, fl = _forming_hl(self._ohlcv_data, bar_index)
                        _ratchet_forming_trails(ev, fh, fl)
                        eh, el = tick_hl if tick_hl is not None else (fh, fl)
                        if eh is not None and el is not None:
                            _update_forming_trade_extremes(ev, eh, el)
                    _discard_realtime_plot_tick(ev)
                    continue
                if snapshot_bar is not None:
                    snapshot_bar()
                finish_bar_plots()
                if self._set_defs_locked:
                    ev._pine_defs_locked = True  # type: ignore[attr-defined]
                    self._set_defs_locked = False
                if self._need_strategy and strategy_events:
                    for e in strategy_state.drain_events():
                        d = e.to_dict()
                        d["script_id"] = self.script_id
                        d["run_id"] = self.run_id
                        self._all_events.append(d)
        if _dbg_batch:
            _dbg_ms = (time.perf_counter() - _dbg_t0) * 1000.0
            _n_run = max(0, n_total - start)
            _dbg(
                "bar-loop done run_id=%s bars=%d in %.2fms (%.1f bars/ms) realtime=%s",
                self.run_id,
                _n_run,
                _dbg_ms,
                (_n_run / _dbg_ms) if _dbg_ms > 0 else float("inf"),
                rt_enabled,
            )
            _stats.latency("interpret.bar_loop", _dbg_ms / 1000.0)
            _stats.count("interpret.bars", _n_run)
        self._n_bars = n_total
        try:
            chart = ctx.get("chart")
            if chart is not None and self._col_time:
                chart.left_visible_bar_time = int(self._col_time[0])
                chart.right_visible_bar_time = int(self._col_time[-1])
        except Exception as _exc:
            _swallow(_exc, what="stamp chart right-visible bar time")

    def append_bars(
        self,
        new_bars: list[dict],
        realtime_ticks: int = 1,
        realtime_bars: int = 0,
        realtime_from_bar: int | None = None,
        realtime_last_bar: bool = False,
    ) -> dict[str, Any]:
        """Append closed bars (O(delta)) and return the full result envelope.

        Realtime window params mirror :meth:`Runtime.run` but apply to the
        appended batch: e.g. ``realtime_ticks=3`` re-visits the last appended
        bar 3 times with ``var`` + TA rollback (``varip`` persists).
        Previously committed bars stay confirmed — windows do not span
        append boundaries.
        """
        if self._error_result is not None:
            return self._error_result
        more = new_bars is not None and len(new_bars) > 0
        self._confirm_forming_last_bar(more_bars=more)
        if self._error_result is not None:
            return self._error_result
        if not more:
            return self.result()
        o_l, h_l, low_l, c_l, v_l, t_l = _pack_ohlcv_columns(new_bars)
        start = len(self._col_open)
        self._ohlcv_data.extend(list(new_bars))
        self._col_open.extend(o_l)
        self._col_high.extend(h_l)
        self._col_low.extend(low_l)
        self._col_close.extend(c_l)
        self._col_vol.extend(v_l)
        self._col_time.extend(t_l)
        # Extend pre-sized plot columns so new writes hit index slots.
        new_n = len(self._col_open)
        try:
            cols = getattr(self.evaluator, "_plot_value_cols", None) or []
            for col in cols:
                if len(col) < new_n:
                    col.extend([None] * (new_n - len(col)))
            self.evaluator._plot_n_bars = new_n  # type: ignore[attr-defined]
        except Exception as _exc:
            _swallow(_exc, what="extend plot columns for appended bars")
        self._series_list_refs = self._build_series_refs()
        rt_first, rt_ticks = _resolve_realtime_first(
            new_n,
            realtime_ticks=realtime_ticks,
            realtime_bars=realtime_bars,
            realtime_from_bar=realtime_from_bar,
            realtime_last_bar=realtime_last_bar,
        )
        if rt_first is not None and rt_first < start:
            # Previously committed bars stay confirmed; only re-tick the tail.
            rt_first = start
        _dbg(
            "append_bars run_id=%s delta=%d start=%d new_total=%d rt_first=%s rt_ticks=%d",
            self.run_id,
            len(new_bars),
            start,
            new_n,
            rt_first,
            rt_ticks,
        )
        _stats.count("delta.append_calls")
        _stats.count("delta.bars_appended", len(new_bars))
        _stats.max_gauge("delta.bars_per_append_max", len(new_bars))
        self._run_batch(start, rt_first=rt_first, rt_ticks=rt_ticks)
        if self._error_result is not None:
            _stats.count("delta.append_errors")
            return self._error_result
        return self.result()

    def update_last_bar(self, bar: dict) -> dict[str, Any]:
        """Re-tick the forming last bar with revised OHLCV (O(1) bars).

        Overwrites the last committed cell in place — bar count and bar
        index do not advance. ``var`` scope, incremental TA windows, and
        broker fills / pending-book / strategy events roll back to bar-open
        before each tick (``varip`` persists), so repeated ticks behave like
        intermediate realtime ticks in :meth:`Runtime.run` and a later
        :meth:`append_bars` stays exact.

        MAE/MFE follows the same two-phase pattern as the interpret feed
        tick path: after the broker restore (phase 1) and again after the
        fills this re-tick triggers (phase 2), the forming bar's envelope —
        its current ``high``/``low`` — is re-applied to open trades via
        ``update_open_trade_extremes`` (persists like ``varip``; fills still
        roll back). Re-applying is idempotent. The call site must pass the
        *cumulative* forming bar (the latest high/low seen so far), which is
        the same contract the data feed poll honours; passing a non-cumulative
        print drops excursions from earlier ticks of the same bar.

        Confirmed :meth:`append_bars` commits (does not restore). Strategy
        series history (``_size_hist`` …) is overwritten, not appended.
        """
        if self._error_result is not None:
            return self._error_result
        if self._n_bars <= 0:
            msg = "update_last_bar requires at least one committed bar"
            raise ValueError(msg)
        if not isinstance(bar, dict):
            msg = f"update_last_bar requires an OHLCV dict, got {type(bar)}"
            raise ValueError(msg)
        (o_l, h_l, low_l, c_l, v_l, t_l) = _pack_ohlcv_columns([bar])
        o, h, low, c, v = o_l[0], h_l[0], low_l[0], c_l[0], v_l[0]
        bar_time = t_l[0]
        idx = self._n_bars - 1
        ev = self.evaluator
        ctx = self.context
        barstate = self._barstate

        # Roll back to bar-open: var scope (varip persists) + TA windows + broker.
        _restore_realtime_scope(ev, self._last_open_var_snap)
        _restore_ta_state(ev, self._last_open_ta_snap)
        if self._last_open_broker_snap is not None:
            ev._strategy_state.restore(self._last_open_broker_snap)
            _ratchet_forming_trails(ev, h, low)
        # D-03 (feed tick-path parity, phase 1/2): re-apply this re-tick's
        # OHLC envelope to open-trade MAE/MFE after the restore, before any
        # fills. ``bar`` is the cumulative forming bar (every re-tick passes
        # the latest high/low seen so far), so re-applying is idempotent and
        # recovers any excursion the restore rolled back.
        if self._need_strategy:
            _update_forming_trade_extremes(ev, h, low)
        # Drop this bar's events/alerts/conditions; the re-visit re-emits.
        try:
            del self._all_events[self._last_open_event_len :]
        except Exception as _exc:
            _swallow(_exc, what="trim strategy events to bar-open")
        try:
            trig = getattr(ev, "_triggered_alerts", None)
            if isinstance(trig, list):
                del trig[self._last_open_alert_len :]
            conds = getattr(ev, "_alert_conditions", None)
            if isinstance(conds, list):
                del conds[self._last_open_cond_len :]
        except Exception as _exc:
            _swallow(_exc, what="trim alert conditions to bar-open")

        # Overwrite packed columns + raw bar (no push; count unchanged).
        self._col_open[idx] = o
        self._col_high[idx] = h
        self._col_low[idx] = low
        self._col_close[idx] = c
        self._col_vol[idx] = v
        self._col_time[idx] = bar_time
        self._ohlcv_data[idx] = bar
        try:
            ev._htf_ohlcv_cache = {}  # type: ignore[attr-defined]
            ev._htf_simple_ta_cache = {}  # type: ignore[attr-defined]
        except Exception as _exc:
            _swallow(_exc, what="drop HTF TA cache for the re-ticked bar")
        ctx["last_bar_time"] = bar_time
        try:
            chart = ctx.get("chart")
            if chart is not None:
                chart.right_visible_bar_time = int(bar_time)
        except Exception as _exc:
            _swallow(_exc, what="stamp chart right-visible bar time")

        # Overwrite host series heads (history[0] is the current bar).
        self.open_series.current = o
        self.open_series.history[0] = o
        self.high_series.current = h
        self.high_series.history[0] = h
        self.low_series.current = low
        self.low_series.history[0] = low
        self.close_series.current = c
        self.close_series.history[0] = c
        self.volume_series.current = v
        self.volume_series.history[0] = v
        self._series_lists["open"][-1] = o
        self._series_lists["high"][-1] = h
        self._series_lists["low"][-1] = low
        self._series_lists["close"][-1] = c
        self._series_lists["volume"][-1] = v
        if self._need_hl2:
            hl2_val = (h + low) * 0.5
            self.hl2_series.current = hl2_val
            self.hl2_series.history[0] = hl2_val
            self._series_lists["hl2"][-1] = hl2_val
        if self._need_hlc3:
            hlc3_val = (h + low + c) / 3.0
            self.hlc3_series.current = hlc3_val
            self.hlc3_series.history[0] = hlc3_val
            self._series_lists["hlc3"][-1] = hlc3_val
        if self._need_ohlc4:
            ohlc4_val = (o + h + low + c) * 0.25
            self.ohlc4_series.current = ohlc4_val
            self.ohlc4_series.history[0] = ohlc4_val
            self._series_lists["ohlc4"][-1] = ohlc4_val
        if self._need_tr:
            prev_c = self._col_close[idx - 1] if idx > 0 else None
            if prev_c is None:
                tr_val = h - low
            else:
                tr_val = max(h - low, abs(h - prev_c), abs(low - prev_c))
            self.tr_series.current = tr_val
            self.tr_series.history[0] = tr_val
            self._series_lists["tr"][-1] = tr_val
        self._prev_close_f = c
        ctx["bar_index"] = idx
        self.time_series.current = bar_time
        self.time_series.history[0] = bar_time
        if self._need_time_close:
            # Last bar of the session: next-bar time unknown → +1d fallback.
            time_close = int(bar_time) + 86_400_000
            self.time_close_series.current = time_close
            self.time_close_series.history[0] = time_close
        ctx.set_bar_time(bar_time)

        # Forming-bar flags (unconfirmed tick, not a new bar).
        barstate.isfirst = idx == 0
        barstate.islast = True
        barstate.isnew = False
        barstate.ishistory = False
        barstate.isrealtime = True
        barstate.isconfirmed = False
        barstate.islastconfirmedhistory = False

        strategy_state = ev._strategy_state
        strategy_events = strategy_state._events
        # Re-visit at the last-bar plot slot (no _plot_bars_done advance).
        try:
            ev._plot_bars_done = idx  # type: ignore[attr-defined]
        except Exception as _exc:
            _swallow(_exc, what="pin plot write index at the last bar")
        ev.reset_plots()
        if self._need_strategy and strategy_events:
            strategy_events.clear()
        if self._need_cross:
            ev._cross_call_i = 0  # type: ignore[attr-defined]
        ev._ta_call_i = 0  # type: ignore[attr-defined]
        ev._plot_call_i = 0  # type: ignore[attr-defined]
        _drop_as_series_cache(ev)
        _dbg(
            "update_last_bar run_id=%s idx=%d bar_time=%s n_bars=%d ohlc=(%s,%s,%s,%s,%s)",
            self.run_id,
            idx,
            bar_time,
            self._n_bars,
            o,
            h,
            low,
            c,
            v,
        )
        _stats.count("delta.update_last_bar_calls")
        # Intra-bar tick path: re-evaluate pending limit/stop orders against
        # the updated forming bar before the script sees it.
        process_pending = getattr(ev, "process_pending_orders", None)
        if self._need_strategy and process_pending is not None and strategy_state.pending_orders:
            try:
                process_pending(open_=o, high=h, low=low, close=c)
            except Exception as e:
                self._error_result = _error_payload(
                    _format_exc_message(
                        f"Order fill error at bar {bar_time} (index {idx})",
                        e,
                    ),
                    kind=ERROR_KIND_ORDER,
                    exc=e,
                    bar_index=idx,
                    bar_time=bar_time,
                )
                _stats.count("interpret.errors", dim="order_fill")
                return self._error_result
        # D-03 (feed tick-path parity, phase 2/2): re-apply this re-tick's
        # OHLC envelope after the fills, so a leg opened by this re-tick's
        # fills keeps this print's excursion (the pre-fill apply above covers
        # trades already open at tick start, including ones this re-tick
        # closes). Idempotent with the interpret broker's per-fill apply.
        if self._need_strategy:
            _update_forming_trade_extremes(ev, h, low)
        _dbg_t0 = time.perf_counter() if _dbg_on() else 0.0
        try:
            ev.visit(self._tree)
        except Exception as e:
            self._error_result = _error_payload(
                _format_exc_message(
                    f"Runtime Error at bar {bar_time} (index {idx})",
                    e,
                ),
                kind=ERROR_KIND_RUNTIME,
                exc=e,
                bar_index=idx,
                bar_time=bar_time,
            )
            _dbg("update_last_bar failed run_id=%s idx=%d: %s", self.run_id, idx, e)
            _stats.count("interpret.errors", dim="update_last_bar")
            return self._error_result
        if _dbg_t0:
            _dbg("update_last_bar done run_id=%s in %.2fms", self.run_id, (time.perf_counter() - _dbg_t0) * 1000.0)
            _stats.latency("delta.update_last_bar", time.perf_counter() - _dbg_t0)
        self._last_bar_unconfirmed = True
        # Overwrite (not append) strategy series history for this bar.
        # Broker restore rewinds hist to bar-open (no last-bar slot yet).
        if self._need_strategy:
            self._commit_last_bar_strategy_hist(strategy_state)
        ev.finish_bar_plots()
        if self._need_strategy and strategy_events:
            for e in strategy_state.drain_events():
                d = e.to_dict()
                d["script_id"] = self.script_id
                d["run_id"] = self.run_id
                self._all_events.append(d)
        return self.result()

    def _commit_last_bar_strategy_hist(self, strategy_state: Any) -> None:
        """Write this bar's strategy series slot (overwrite, or append after restore)."""
        try:
            if len(strategy_state._size_hist) < self._n_bars:
                strategy_state.snapshot_bar_series()
                return
            if strategy_state._size_hist:
                strategy_state._size_hist[-1] = strategy_state.signed_position_size()
            if strategy_state._avg_price_hist:
                if strategy_state.position_direction == "flat":
                    strategy_state._avg_price_hist[-1] = float("nan")
                else:
                    strategy_state._avg_price_hist[-1] = float(strategy_state.entry_price)
            if strategy_state._closed_trades_hist:
                strategy_state._closed_trades_hist[-1] = float(len(strategy_state.closed_trades))
        except Exception as _exc:
            _swallow(_exc, what="commit last-bar strategy history")

    def _confirm_forming_last_bar(self, *, more_bars: bool = False) -> None:
        """Re-visit the last bar as confirmed after unconfirmed forming ticks.

        Mirrors :meth:`update_last_bar`'s two-phase envelope handling for
        open-trade MAE/MFE: phase 1 re-applies the confirmed print's envelope
        after the broker restore (before the fills, so a trade closed by the
        re-visit keeps the print's excursion) and phase 2 re-applies it after
        the fills (so a leg opened by them keeps it too). Re-applying is
        idempotent (max-based) with the interpret broker's per-fill apply.
        """
        if not self._last_bar_unconfirmed or self._n_bars <= 0 or self._error_result is not None:
            return
        ev = self.evaluator
        barstate = self._barstate
        idx = self._n_bars - 1
        bar_time = self._col_time[idx] if self._col_time else 0
        _restore_realtime_scope(ev, self._last_open_var_snap)
        _restore_ta_state(ev, self._last_open_ta_snap)
        # Working orders placed on the forming bar survive confirmation
        # (reference Pine): only fills / equity roll back to bar-open.
        working: dict[str, Any] = {}
        if self._last_open_broker_snap is not None:
            st = ev._strategy_state
            working = {
                oid: o for oid, o in getattr(st, "pending_orders", {}).items() if getattr(o, "placed_bar", -1) == idx
            }
            ev._strategy_state.restore(self._last_open_broker_snap)
            _ratchet_forming_trails(ev, self._col_high[idx], self._col_low[idx])
            _update_forming_trade_extremes(ev, self._col_high[idx], self._col_low[idx])
            for oid, o in working.items():
                st.pending_orders.setdefault(oid, o)
        try:
            del self._all_events[self._last_open_event_len :]
        except Exception as _exc:
            _swallow(_exc, what="trim strategy events to bar-open")
        try:
            trig = getattr(ev, "_triggered_alerts", None)
            if isinstance(trig, list):
                del trig[self._last_open_alert_len :]
            conds = getattr(ev, "_alert_conditions", None)
            if isinstance(conds, list):
                del conds[self._last_open_cond_len :]
        except Exception as _exc:
            _swallow(_exc, what="trim alert conditions to bar-open")
        barstate.isfirst = idx == 0
        # Empty append confirms in place (still last); a follow-on batch is not.
        barstate.islast = not more_bars
        barstate.isnew = True
        barstate.ishistory = True
        barstate.isrealtime = False
        barstate.isconfirmed = True
        barstate.islastconfirmedhistory = not more_bars
        o, h, low, c, v = (
            self._col_open[idx],
            self._col_high[idx],
            self._col_low[idx],
            self._col_close[idx],
            self._col_vol[idx],
        )
        self.open_series.current = o
        self.open_series.history[0] = o
        self.high_series.current = h
        self.high_series.history[0] = h
        self.low_series.current = low
        self.low_series.history[0] = low
        self.close_series.current = c
        self.close_series.history[0] = c
        self.volume_series.current = v
        self.volume_series.history[0] = v
        ctx = self.context
        ctx["bar_index"] = idx
        self.time_series.current = bar_time
        self.time_series.history[0] = bar_time
        ctx.set_bar_time(bar_time)
        try:
            ev._plot_bars_done = idx  # type: ignore[attr-defined]
        except Exception as _exc:
            _swallow(_exc, what="pin plot write index at the last bar")
        ev.reset_plots()
        strategy_state = ev._strategy_state
        strategy_events = strategy_state._events
        if self._need_strategy and strategy_events:
            strategy_events.clear()
        if self._need_cross:
            ev._cross_call_i = 0  # type: ignore[attr-defined]
        ev._ta_call_i = 0  # type: ignore[attr-defined]
        ev._plot_call_i = 0  # type: ignore[attr-defined]
        _drop_as_series_cache(ev)
        process_pending = getattr(ev, "process_pending_orders", None)
        if self._need_strategy and process_pending is not None and strategy_state.pending_orders:
            try:
                process_pending(open_=o, high=h, low=low, close=c)
            except Exception as e:
                self._error_result = _error_payload(
                    _format_exc_message(
                        f"Order fill error at bar {bar_time} (index {idx})",
                        e,
                    ),
                    kind=ERROR_KIND_ORDER,
                    exc=e,
                    bar_index=idx,
                    bar_time=bar_time,
                )
                _stats.count("interpret.errors", dim="order_fill")
                return
        # D-03 (confirmation path, phase 2/2): re-apply this print's envelope
        # after the fills, so a leg opened by this re-visit's fills keeps the
        # print's excursion (the pre-fill apply above covers trades already
        # open at restore, including ones this re-visit closes). Idempotent
        # with the interpret broker's per-fill apply.
        if self._need_strategy:
            _update_forming_trade_extremes(ev, h, low)
        try:
            ev.visit(self._tree)
        except Exception as e:
            self._error_result = _error_payload(
                _format_exc_message(
                    f"Runtime Error at bar {bar_time} (index {idx})",
                    e,
                ),
                kind=ERROR_KIND_RUNTIME,
                exc=e,
                bar_index=idx,
                bar_time=bar_time,
            )
            return
        # Overwrite (not append) — the forming bar already has a history slot.
        # Broker restore rewinds hist to bar-open (no last-bar slot yet).
        if self._need_strategy:
            self._commit_last_bar_strategy_hist(strategy_state)
        ev.finish_bar_plots()
        if self._need_strategy and strategy_events:
            for e in strategy_state.drain_events():
                d = e.to_dict()
                d["script_id"] = self.script_id
                d["run_id"] = self.run_id
                self._all_events.append(d)
        self._last_bar_unconfirmed = False

    def result(self) -> dict[str, Any]:
        """Build the same envelope as ``Runtime.run`` for bars committed so far."""
        if self._error_result is not None:
            return self._error_result
        ev = self.evaluator
        series_map: dict[str, list[Any]] = {}
        plot_meta: dict[str, dict[str, Any]] = {}
        final_series: list[Any] = []
        n_result_bars = self._n_bars
        if not self._light_plots:
            value_cols = getattr(ev, "_plot_value_cols", None) or []
            meta_list = getattr(ev, "_plot_meta_list", None) or []
            bars_done = int(getattr(ev, "_plot_bars_done", 0) or 0)
            pack_dirty = bool(getattr(ev, "_plot_pack_dirty", False))
            if value_cols:
                n_result_bars = bars_done if bars_done > 0 else len(value_cols[0])
            series_map, plot_meta, final_series = _pack_interpret_plot_columns(
                value_cols,
                meta_list,
                bars_done=bars_done,
                pack_dirty=pack_dirty,
            )
        drawings: list[dict] = []
        try:
            from pynescript.ast.evaluator.builtins.drawing import DrawingRegistry

            if not DrawingRegistry.is_empty():
                bar_times = [int(t or 0) for t in self._col_time]
                drawings = DrawingRegistry.export_for_api(bar_times)
        except Exception:
            drawings = []
        alerts: list[dict[str, Any]] = []
        alert_conditions: list[dict[str, Any]] = []
        if self._need_alerts:
            try:
                try:
                    from pynescript.ast.evaluator.builtins.alerts import export_alerts_from_evaluator

                    alerts = list(export_alerts_from_evaluator(ev) or [])
                except ImportError:
                    raw = getattr(ev, "get_triggered_alerts", None)
                    items = raw() if callable(raw) else getattr(ev, "_triggered_alerts", None) or []
                    for a in items or []:
                        if hasattr(a, "to_dict"):
                            alerts.append(a.to_dict())
                        elif isinstance(a, dict):
                            alerts.append(dict(a))
                exp_c = getattr(ev, "export_alert_conditions", None)
                if callable(exp_c):
                    alert_conditions = list(exp_c() or [])
            except Exception:
                alerts = []
                alert_conditions = []
            for a in alerts:
                if isinstance(a, dict):
                    a.setdefault("script_id", self.script_id)
                    a.setdefault("run_id", self.run_id)
        decl = getattr(ev, "_script_declaration", None)
        overlay = True
        script_name = "plot"
        script_type = "indicator"
        if decl is not None:
            script_type = str(getattr(decl, "script_type", "indicator") or "indicator")
            title = str(getattr(decl, "title", "") or "").strip()
            if title:
                script_name = title
            if hasattr(decl, "overlay"):
                overlay = bool(decl.overlay)
            else:
                kw = getattr(decl, "kwargs", None) or {}
                if "overlay" in kw:
                    overlay = bool(kw["overlay"])
                else:
                    overlay = script_type == "strategy"
        drawing_limits: dict[str, int] = {}
        try:
            from pynescript.ast.evaluator.builtins.drawing import DrawingRegistry

            drawing_limits = DrawingRegistry.limits_dict()
        except Exception:
            drawing_limits = {}
        input_defs: list[dict[str, Any]] = []
        try:
            decls = list(getattr(ev, "_input_declarations", None) or [])
            seen_titles: set[str] = set()
            for d in decls:
                if not isinstance(d, dict):
                    continue
                t = str(d.get("title") or "")
                if t and t in seen_titles:
                    continue
                if t:
                    seen_titles.add(t)
                safe: dict[str, Any] = {}
                for k, v in d.items():
                    if isinstance(v, (str, int, float, bool)) or v is None:
                        safe[k] = v
                    elif isinstance(v, (list, tuple)):
                        safe[k] = [str(x) if not isinstance(x, (str, int, float, bool, type(None))) else x for x in v]
                    else:
                        safe[k] = str(v)
                input_defs.append(safe)
        except Exception:
            input_defs = []
        eval_ms = (time.perf_counter() - self._t_eval0) * 1000.0
        total_ms = (time.perf_counter() - self._t_total0) * 1000.0
        line_rows = _export_line_profile(ev) if self._profiler else []
        meta_out: dict[str, Any] = {
            "overlay": overlay,
            "script_name": script_name,
            "script_type": script_type,
            "inputs": input_defs,
        }
        if drawing_limits:
            meta_out.update(drawing_limits)
        out: dict[str, Any] = {
            "plots": final_series,
            "series": series_map,
            "plot_meta": plot_meta,
            "events": list(self._all_events),
            "drawings": drawings,
            "alerts": alerts,
            "inputs": input_defs,
            "count": n_result_bars,
            "script_id": self.script_id,
            "run_id": self.run_id,
            "mode": "interpret",
            "overlay": overlay,
            "script_name": script_name,
            "script_type": script_type,
            "meta": meta_out,
            "session_bars": self._n_bars,
            # Bar-time axis of the evaluated window. The engine's stored series
            # can have gaps (a missed minute), so a client that joins the
            # series by index displaces the plot; the axis lets it join by
            # time instead (AXIS ``alignSeriesToTimes``).
            "times": [int(t or 0) for t in self._col_time[:n_result_bars]],
        }
        if alert_conditions:
            out["alert_conditions"] = alert_conditions
        return _attach_logs_profile(
            out,
            total_ms=total_ms,
            bars=n_result_bars,
            mode="interpret",
            parse_ms=self._parse_ms,
            eval_ms=eval_ms,
            lines=line_rows,
        )


class Runtime:
    """Bar-mode host that evaluates Pine over OHLCV (interpret / compile / auto).

    Builds symbol namespaces, seeds series history, captures plots via
    :class:`~pynescript.runtime.evaluator.CustomEvaluator`, and returns a
    JSON-friendly result dict for AXIS and the Pro API.
    """

    def __init__(self, symbol: str = "AAPL", run_id: str | None = None, timeframe: str | None = None):
        """Initialize the runtime with optional symbol configuration.

        Args:
            symbol: The symbol to use for the runtime (default: "AAPL")
            run_id: Optional unique run identifier. Generated if not provided.
            timeframe: Chart timeframe of the bars in Pine ``timeframe.period``
                form (``"30S"``, ``"15"``, ``"240"``, ``"D"``, ``"W"``, ``"M"``).
                Drives ``timeframe.*`` on both hosts; ``None`` is a daily chart.
        """
        self.symbol = symbol
        self.timeframe = timeframe
        self._run_id = run_id or uuid.uuid4().hex[:16]
        self._syminfo = Syminfo()
        self._syminfo.tickerid = symbol
        self._syminfo.prefix = self._extract_prefix(symbol)
        bare = self._extract_ticker(symbol)
        self._syminfo.ticker = bare
        self._syminfo.root = bare
        # ``name`` is the bare ticker in TV for most asset classes
        self._syminfo.name = bare or symbol

        # February 2025: bid/ask variables (only available on 1T timeframe)
        self._bid: float | None = None
        self._ask: float | None = None

        # November 2026: aggressor side (1=buy, 2=sell) only meaningful on 1T.
        self._aggressor_side: int | None = None

        # November 2024: main ticker reference
        self._main_tickerid: str = symbol

    def _extract_prefix(self, symbol: str) -> str:
        """Extract prefix from symbol (e.g., 'NASDAQ' from 'NASDAQ:AAPL')."""
        if ":" in symbol:
            return symbol.split(":", maxsplit=1)[0]
        return ""

    def _extract_ticker(self, symbol: str) -> str:
        """Extract bare ticker from symbol (e.g., 'AAPL' from 'NASDAQ:AAPL')."""
        if ":" in symbol:
            return symbol.split(":", maxsplit=1)[1]
        return symbol

    def _make_chart(self, ohlcv_data: list | None = None) -> Chart:
        """Build a Chart host object seeded with viewport times from bars."""
        chart = Chart()
        if ohlcv_data:
            first_t = ohlcv_data[0].get("time", 0) or 0
            last_t = ohlcv_data[-1].get("time", 0) or 0
            chart.left_visible_bar_time = first_t
            chart.right_visible_bar_time = last_t
        return chart

    def configure_footprint(self, footprint_data: dict) -> None:
        """Configure syminfo based on footprint data.

        Args:
            footprint_data: Dictionary containing footprint configuration
        """
        if "isin" in footprint_data:
            self._syminfo.isin = footprint_data["isin"]
        if "current_contract" in footprint_data:
            self._syminfo.current_contract = footprint_data["current_contract"]

    def update_bid_ask(self, bid: float | None, ask: float | None) -> None:
        """Update bid/ask prices (February 2025 feature).

        Args:
            bid: Bid price (highest buy order)
            ask: Ask price (lowest sell order)
        """
        self._bid = bid
        self._ask = ask

    def update_aggressor_side(self, side: int | None) -> None:
        """Update the current aggressor side (November 2026 feature).

        Only ``1`` (``aggressor.buy``) and ``2`` (``aggressor.sell``) are
        meaningful; anything else is treated as unknown (``na``) so hosts
        never invent a value.
        """
        self._aggressor_side = side if side in (1, 2) else None

    def create_session(
        self,
        source_code: str,
        ohlcv_data: list[dict],
        data_feed=None,
        data_provider=None,
        inputs: dict | None = None,
        libraries: list[dict[str, Any]] | None = None,
        profiler: bool = False,
        mode: str | None = None,
        realtime_ticks: int = 1,
        realtime_bars: int = 0,
        realtime_from_bar: int | None = None,
        realtime_last_bar: bool = False,
    ) -> InterpretSession:
        """Create a persistent interpret session for O(delta) appends.

        Runs the initial bars once, then use
        ``session.append_bars(new_closed_bars)`` for each new candle and
        ``session.update_last_bar(partial_bar)`` for forming-bar ticks.
        ``mode`` must be omitted or ``"interpret"`` (compile has no
        resumable evaluator state). Realtime window params mirror
        :meth:`run` and apply to the initial bars.
        """
        mode_norm = (mode or "interpret").strip().lower() if mode else "interpret"
        if mode_norm != "interpret":
            msg = f"create_session supports interpret only, got {mode!r}"
            raise ValueError(msg)
        return InterpretSession(
            self,
            source_code,
            list(ohlcv_data),
            data_feed=data_feed,
            data_provider=data_provider,
            inputs=inputs,
            libraries=libraries,
            profiler=profiler,
            realtime_ticks=realtime_ticks,
            realtime_bars=realtime_bars,
            realtime_from_bar=realtime_from_bar,
            realtime_last_bar=realtime_last_bar,
        )

    def run(
        self,
        source_code: str,
        ohlcv_data: list[dict],
        data_feed=None,
        data_provider=None,
        mode: str | None = None,
        inputs: dict | None = None,
        profiler: bool = False,
        timeout_seconds: float | None = None,
        libraries: list[dict[str, Any]] | None = None,
        *,
        realtime_last_bar: bool = False,
        realtime_ticks: int = 1,
        realtime_bars: int = 0,
        realtime_from_bar: int | None = None,
    ):
        """
        Execute the script over the provided OHLCV data.

        Args:
            source_code: Pine Script source to run.
            ohlcv_data: List of dicts with 'open', 'high', 'low', 'close', 'time'.
            data_feed: Optional realtime DataFeed for request.* live data.
                When a realtime window is active, last-bar ticks also call
                ``poll_ohlcv`` (sync) so each tick sees a forming candle.
                Without a feed (or when poll returns None), ticks re-visit
                the same OHLC.
            data_provider: Optional historical provider for request.* .
            mode:
                ``"interpret"`` — AST walker.
                ``"compile"`` — Numba (numeric) or pure-Python object bar loop.
                ``"auto"`` — try compile; on eligibility fail / compile error /
                runtime error fall back to interpret (reason in
                ``compile_fallback_reason``). Non-empty ``inputs`` skip compile
                (overrides not applied on compile path).
                Default when omitted: ``PYNE_RUNTIME_MODE`` env, else
                ``"interpret"``. Pro API ``RUN_SCHEMA`` defaults body ``mode``
                to ``"auto"`` when the field is absent.
            inputs: Optional Pine ``input.*`` overrides keyed by title.
                Applied on interpret only; auto with overrides uses interpret.
            profiler: When true, collect per-line timings for AXIS gutter.
                Forces interpret (compile has no statement walk).
            libraries: Optional list of ``{namespace, name, version, source}``
                dicts registered via ``register_library_source`` before
                ``import ns/Name/ver`` resolves (AXIS git publish emulator).
            timeout_seconds: Optional wall-clock budget (edge workers / cron).
                When exceeded, interpret stops early and returns partial
                results with ``timed_out=True`` and ``error`` set.
                ``None`` = no limit. Checked every 32 bars on the hot path.
            realtime_last_bar: When true, the last bar is visited with
                ``barstate.isrealtime=True`` (forming bar: ``ishistory=False``).
                Default false keeps historical hosts unchanged (``isrealtime``
                always false). Ignored when ``realtime_bars > 0`` or
                ``realtime_from_bar`` is set (those define a multi-bar
                realtime window instead). Honored on interpret and
                object-mode compile (numeric nopython stays historical).
            realtime_ticks: How many times to re-visit each bar in the
                realtime window. Values ``>1`` also enable last-bar realtime
                when no window is set via ``realtime_bars`` /
                ``realtime_from_bar`` (same as ``realtime_last_bar=True``).
                Intermediate ticks discard plot cells so series length stays
                one sample per bar; final tick keeps ``varip`` re-init
                semantics. Default ``1``. Honored on interpret and
                object-mode compile.
            realtime_bars: When ``>0``, the last *K* bars
                (``[n_bars - K, n_bars)``) are treated as realtime-forming
                with multi-tick re-eval. Historical bars before that window
                stay ``ishistory=True`` / ``isrealtime=False``. Default ``0``
                keeps legacy last-bar-only behavior when
                ``realtime_last_bar`` / ``realtime_ticks`` are used.
                Honored on interpret and object-mode compile.
            realtime_from_bar: Absolute start index of the realtime window
                ``[realtime_from_bar, n_bars)``. When set, overrides
                ``realtime_bars`` and last-bar-only flags for window extent.
                Clamped to ``[0, n_bars)``. ``None`` (default) does not open
                a window by itself. Honored on interpret and object-mode
                compile.

        Returns:
            dict with 'series': list of plotted values for each bar.
            Auto mode also sets ``auto_backend`` (``compile``|``interpret``)
            and may set ``compile_fallback_reason``.
        """
        if mode is None or mode == "":
            mode = os.environ.get("PYNE_RUNTIME_MODE", "interpret")
        mode_norm = (mode or "interpret").strip().lower()
        # Line profiler needs the AST walker — skip compile when enabled.
        if profiler and mode_norm in ("compile", "auto"):
            mode_norm = "interpret"
        _dbg(
            "Runtime.run symbol=%s run_id=%s mode=%s normalized=%s bars=%d profiler=%s "
            "inputs=%d libraries=%d timeout=%s",
            getattr(self, "symbol", "?"),
            self._run_id,
            mode,
            mode_norm,
            len(ohlcv_data) if ohlcv_data else 0,
            profiler,
            len(inputs) if inputs else 0,
            len(libraries) if libraries else 0,
            timeout_seconds,
        )
        _stats.count("run.by_mode", dim=mode_norm)
        if mode_norm == "compile":
            return self._run_compiled(
                source_code,
                ohlcv_data,
                libraries=libraries,
                data_feed=data_feed,
                data_provider=data_provider,
                realtime_last_bar=realtime_last_bar,
                realtime_ticks=realtime_ticks,
                realtime_bars=realtime_bars,
                realtime_from_bar=realtime_from_bar,
            )
        if mode_norm == "auto":
            return self._run_auto(
                source_code,
                ohlcv_data,
                data_feed=data_feed,
                data_provider=data_provider,
                inputs=inputs,
                timeout_seconds=timeout_seconds,
                libraries=libraries,
                realtime_last_bar=realtime_last_bar,
                realtime_ticks=realtime_ticks,
                realtime_bars=realtime_bars,
                realtime_from_bar=realtime_from_bar,
            )
        if mode_norm not in ("interpret",):
            return _error_payload(
                f"Unknown mode: {mode!r} (use interpret|compile|auto)",
                kind=ERROR_KIND_MODE,
            )
        # Stash for interpret bar loop (avoids threading through every helper).
        self._timeout_seconds = timeout_seconds

        t_total0 = time.perf_counter()
        # Fresh log buffer per run so messages never leak across /run calls.
        _clear_pine_logger()
        n_bars_hint = len(ohlcv_data) if ohlcv_data else 0

        # Wire request.* sources: chart bars as historical provider when unset.
        # Soft-fail by design: missing/broken feeds fall back to request.* mocks.
        try:
            from pynescript.util.data import resolve_request_sources

            data_feed, data_provider = resolve_request_sources(
                data_feed=data_feed,
                data_provider=data_provider,
                chart_bars=ohlcv_data,
                symbol=getattr(self, "symbol", "CHART") or "CHART",
            )
        except Exception as _exc:  # intentional soft-fail → mock data
            _swallow(_exc, what="resolve request data sources")

        # Parse once (cached by source hash for multi-run hosts)
        t_parse0 = time.perf_counter()
        try:
            tree = _parse_script(source_code)
        except Exception as e:
            parse_ms = (time.perf_counter() - t_parse0) * 1000.0
            return _attach_logs_profile(
                _error_payload(
                    _format_exc_message("Parse Error", e),
                    kind=ERROR_KIND_PARSE,
                    exc=e,
                ),
                total_ms=(time.perf_counter() - t_total0) * 1000.0,
                bars=n_bars_hint,
                mode="interpret",
                parse_ms=parse_ms,
                eval_ms=0.0,
            )
        parse_ms = (time.perf_counter() - t_parse0) * 1000.0
        t_eval0 = time.perf_counter()

        # Initialize Series (PYNE_SERIES_RING=1 → chronological O(1) lookback).
        # Default off: classic PineSeries (newest-first deque). When the ring
        # is on, current_series is a tail view (no dual list write). History
        # length follows max_bars_back / PYNE_SERIES_MAX when larger than 1000.
        _cap_on = series_cap_enabled()
        _mbb_decl = parse_max_bars_back_from_source(source_code)
        _host_series_cap = resolve_series_cap(max_bars_back=_mbb_decl)
        _ps_hist = pineseries_history_length(series_cap=_host_series_cap)
        open_series = make_pine_series(history_length=_ps_hist)
        high_series = make_pine_series(history_length=_ps_hist)
        low_series = make_pine_series(history_length=_ps_hist)
        close_series = make_pine_series(history_length=_ps_hist)
        volume_series = make_pine_series(history_length=_ps_hist)
        hl2_series = make_pine_series(history_length=_ps_hist)
        hlc3_series = make_pine_series(history_length=_ps_hist)
        ohlc4_series = make_pine_series(history_length=_ps_hist)
        tr_series = make_pine_series(history_length=_ps_hist)  # true range
        # time / time_close are series (time[1] = previous bar open time). Scalar
        # overwrite broke history lookbacks used by year_sum-style TTM windows.
        time_series = make_pine_series(history_length=_ps_hist)
        time_close_series = make_pine_series(history_length=_ps_hist)

        # Context initialization (daily chart unless the host set ``timeframe``).
        # LazyCalendarContext: calendar series (year/month/…) materialise on read.
        tf = _chart_timeframe(getattr(self, "timeframe", None))
        barstate = Barstate()
        context: LazyCalendarContext = LazyCalendarContext(
            {
                "open": open_series,
                "high": high_series,
                "low": low_series,
                "close": close_series,
                "volume": volume_series,
                "hl2": hl2_series,
                "hlc3": hlc3_series,
                "ohlc4": ohlc4_series,
                "tr": tr_series,
                # Symbol info namespace (November 2025: syminfo.isin, July 2025: syminfo.current_contract)
                "syminfo": self._syminfo,
                "barstate": barstate,
                "chart": self._make_chart(ohlcv_data),
                **_timeframe_context(tf),
                # Per-bar counters updated in the loop below.
                # last_bar_time is filled after shared OHLCV packing (synthetic time
                # when host omits bar times — same as compile time_arr).
                "bar_index": 0,
                "time": time_series,
                "time_close": time_close_series,
                "last_bar_index": max(0, len(ohlcv_data) - 1),
                "last_bar_time": 0,
            }
        )

        evaluator = CustomEvaluator(context=context, data_feed=data_feed, data_provider=data_provider)
        evaluator.reset_var_declarations()
        for lib in libraries or []:
            if not isinstance(lib, dict):
                continue
            ns = str(lib.get("namespace") or "")
            name = str(lib.get("name") or "")
            src = str(lib.get("source") or "")
            try:
                ver = int(lib.get("version") or 1)
            except (TypeError, ValueError):
                ver = 1
            if ns and name and src:
                try:
                    evaluator.register_library_source(ns, name, ver, src)
                except Exception as _exc:
                    _swallow(_exc, what="register library source")
        # Host UI overrides for input.* (keyed by title)
        if inputs and isinstance(inputs, dict):
            try:
                evaluator._input_overrides = dict(inputs)  # type: ignore[attr-defined]
            except (AttributeError, TypeError, ValueError) as _exc:
                _swallow(_exc, what="apply input overrides")
        try:
            evaluator._input_declarations = []  # type: ignore[attr-defined]
        except (AttributeError, TypeError) as _exc:
            _swallow(_exc, what="reset input declarations")
        # Per-line timing map (line → [ms_sum, execs]); visit_Script aggregates.
        if profiler:
            try:
                evaluator._pine_line_profile = {}  # type: ignore[attr-defined]
            except (AttributeError, TypeError) as _exc:
                _swallow(_exc, what="reset line profile")

        # Phase 2.5: corpus / success-only — skip plot columns + input meta (default off).
        light_plots = _env_truthy("PYNE_LIGHT_PLOTS")
        evaluator._pine_light_plots = light_plots  # type: ignore[attr-defined]
        # fill() needs plot() → Plot handles; skip PlotRegistry otherwise (big host win).
        # Light mode never needs registry (fill soft-fails; corpus only cares OK/fail).
        if light_plots:
            evaluator._pine_need_plot_ids = False  # type: ignore[attr-defined]
        else:
            evaluator._pine_need_plot_ids = bool(_FILL_CALL_RE.search(source_code))  # type: ignore[attr-defined]

        # Append-only chronological OHLCV lists for ta.* helpers (oldest → newest).
        # Avoid rebuilding via list(reversed(PineSeries.history)) every bar.
        # Ring path replaces these with ChronoTailView after series_cap is known.
        _use_ring = series_ring_enabled()
        _series_lists: dict[str, list] = {
            "open": [],
            "high": [],
            "low": [],
            "close": [],
            "volume": [],
            "hl2": [],
            "hlc3": [],
            "ohlc4": [],
            "tr": [],
        }
        evaluator.current_series = _series_lists

        # Fresh drawing registries so leftover labels/lines from prior runs
        # (or tests) do not leak into this response.
        try:
            from pynescript.ast.evaluator.builtins.drawing import DrawingRegistry

            DrawingRegistry.reset()
        except Exception as _exc:
            _swallow(_exc, what="reset drawing registry")

        # Alert engine: clear per-run so prior jobs do not leak firings
        clear_alerts = getattr(evaluator, "clear_alerts", None)
        if callable(clear_alerts):
            try:
                clear_alerts()
            except Exception as _exc:
                _swallow(_exc, what="clear alert buffers")

        all_events: list[dict] = []
        all_events_append = all_events.append

        # Generate stable script_id from source hash
        script_id = hashlib.sha256(source_code.encode("utf-8")).hexdigest()[:16]
        run_id = self._run_id

        n_bars = len(ohlcv_data)
        last_bar_i = n_bars - 1
        # Pre-size plot columns so capture writes by bar index (no append/resize).
        evaluator._plot_n_bars = n_bars  # type: ignore[attr-defined]
        # Shared host packing (same volume/time defaults as mode=compile).
        # Cached by list identity so warm interpret re-runs skip the dict walk.
        col_open, col_high, col_low, col_close, col_vol, col_time = _pack_ohlcv_columns_cached(ohlcv_data)
        try:
            evaluator._htf_full_ohlcv = {  # type: ignore[attr-defined]
                "open": col_open,
                "high": col_high,
                "low": col_low,
                "close": col_close,
                "volume": col_vol,
                "time": col_time,
            }
        except Exception as _exc:
            _swallow(_exc)
        if col_time:
            context["last_bar_time"] = col_time[-1]
            # Chart viewport times track packed bar-open ms (incl. synthetic).
            try:
                chart = context.get("chart")
                if chart is not None:
                    chart.left_visible_bar_time = int(col_time[0])
                    chart.right_visible_bar_time = int(col_time[-1])
            except Exception as _exc:
                _swallow(_exc, what="stamp chart right-visible bar time")
        has_bid_ask = False
        for b in ohlcv_data:
            if isinstance(b, dict) and (("bid" in b) or ("ask" in b)):
                has_bid_ask = True
                break
        # input.source can pick derived names that never appear as identifiers.
        # Derived host series also see library bodies (they can reference
        # hl2/hlc3/... with no trace in the consumer source).
        scan_src = _scan_text_with_libraries(source_code, libraries)
        need_src_input = bool(_INPUT_SOURCE_RE.search(scan_src))
        need_hl2 = need_src_input or bool(_HL2_RE.search(scan_src)) or bool(_AO_RE.search(scan_src))
        need_hlc3 = need_src_input or bool(_HLC3_RE.search(scan_src)) or bool(_VWAP_RE.search(scan_src))
        need_ohlc4 = need_src_input or bool(_OHLC4_RE.search(scan_src))
        need_tr = need_src_input or bool(_TR_RE.search(scan_src))
        need_time_close = bool(_TIME_CLOSE_RE.search(scan_src))
        need_strategy = bool(_STRATEGY_NAME_RE.search(source_code))
        need_alerts = bool(_ALERT_CALL_RE.search(source_code))
        need_cross = "crossover" in source_code or "crossunder" in source_code or "ta.cross(" in source_code

        # Pre-bind hot locals (series lists, methods, strategy buffers)
        sl_open = _series_lists["open"]
        sl_high = _series_lists["high"]
        sl_low = _series_lists["low"]
        sl_close = _series_lists["close"]
        sl_vol = _series_lists["volume"]
        sl_hl2 = _series_lists["hl2"]
        sl_hlc3 = _series_lists["hlc3"]
        sl_ohlc4 = _series_lists["ohlc4"]
        sl_tr = _series_lists["tr"]
        # Keep a tuple of list refs for in-place series-cap trim (no rebind).
        # Only include lists that are actually appended each bar.
        _series_list_refs_list = [sl_open, sl_high, sl_low, sl_close, sl_vol]
        if need_tr:
            _series_list_refs_list.append(sl_tr)
        if need_hl2:
            _series_list_refs_list.append(sl_hl2)
        if need_hlc3:
            _series_list_refs_list.append(sl_hlc3)
        if need_ohlc4:
            _series_list_refs_list.append(sl_ohlc4)
        _series_list_refs = tuple(_series_list_refs_list)
        # T1: cap append-only current_series to max_bars_back / _SERIES_MAX.
        # Flag PYNE_SERIES_CAP (default ON). Disable with PYNE_SERIES_CAP=0.
        _ev_series_max = int(getattr(evaluator, "_SERIES_MAX", 256) or 256)
        series_cap = resolve_series_cap(
            series_max=_ev_series_max,
            max_bars_back=_mbb_decl,
        )
        # Prefer host resolution already computed; re-resolve if evaluator
        # exposed a different _SERIES_MAX (keep max of both bases).
        if series_cap < _host_series_cap:
            # Keep the larger of pre-eval host cap and evaluator-based cap.
            series_cap = max(series_cap, _host_series_cap)
        _do_series_cap = _cap_on
        _series_trim_limit = series_cap_limit(series_cap) if _do_series_cap else 0
        # Short charts never hit the slack limit — skip the per-bar length check.
        if _do_series_cap and n_bars <= _series_trim_limit:
            _do_series_cap = False
        # Stash for tests / hosts that inspect the last run policy.
        try:
            evaluator._pine_series_cap = series_cap if _do_series_cap else None  # type: ignore[attr-defined]
            evaluator._pine_series_cap_enabled = _do_series_cap  # type: ignore[attr-defined]
        except Exception as _exc:
            _swallow(_exc, what="seed series cap for the evaluator")

        if _use_ring:
            from pynescript.ast.evaluator.series_buffer import ChronoTailView

            # Cap-off: expose the full ring window (history floor / max_bars_back).
            _tail_keep = series_cap if _do_series_cap else _ps_hist

            def _tail(series: Any) -> ChronoTailView:
                return ChronoTailView(series.buffer, keep=_tail_keep)

            evaluator.current_series = {
                "open": _tail(open_series),
                "high": _tail(high_series),
                "low": _tail(low_series),
                "close": _tail(close_series),
                "volume": _tail(volume_series),
                "hl2": _tail(hl2_series),
                "hlc3": _tail(hlc3_series),
                "ohlc4": _tail(ohlc4_series),
                "tr": _tail(tr_series),
            }
            _do_series_cap = False  # no list prefix trim; view already windows
            sl_open = sl_high = sl_low = sl_close = sl_vol = sl_tr = None
            sl_hl2 = sl_hlc3 = sl_ohlc4 = None
            _series_list_refs = ()

        # Inline .current + history.appendleft (works for deque and ring view).
        # Avoids a Python PineSeries.update call per series per bar.
        open_al = open_series.history.appendleft
        high_al = high_series.history.appendleft
        low_al = low_series.history.appendleft
        close_al = close_series.history.appendleft
        volume_al = volume_series.history.appendleft
        time_al = time_series.history.appendleft
        hl2_al = hl2_series.history.appendleft if need_hl2 else None
        hlc3_al = hlc3_series.history.appendleft if need_hlc3 else None
        ohlc4_al = ohlc4_series.history.appendleft if need_ohlc4 else None
        tr_al = tr_series.history.appendleft if need_tr else None
        time_close_al = time_close_series.history.appendleft if need_time_close else None

        # Historical defaults. Opt-in realtime window overrides
        # isrealtime / ishistory / isconfirmed / isnew per tick below.
        barstate.isnew = True
        barstate.ishistory = True
        barstate.isconfirmed = True
        barstate.isrealtime = False
        try:
            _rt_ticks = int(realtime_ticks)
        except (TypeError, ValueError):
            _rt_ticks = 1
        _rt_ticks = max(_rt_ticks, 1)
        try:
            _rt_bars = int(realtime_bars)
        except (TypeError, ValueError):
            _rt_bars = 0
        _rt_bars = max(_rt_bars, 0)
        # Resolve realtime window start index (inclusive), or None = historical only.
        # Precedence: realtime_from_bar > realtime_bars > last-bar-only flags.
        _rt_first: int | None = None
        if realtime_from_bar is not None:
            try:
                _rt_first = int(realtime_from_bar)
            except (TypeError, ValueError):
                _rt_first = 0
            _rt_first = max(_rt_first, 0)
            if _rt_first >= n_bars:
                # Window empty → no realtime bars (historical path).
                _rt_first = None
        elif _rt_bars > 0:
            _rt_first = n_bars - _rt_bars if n_bars > _rt_bars else 0
        elif bool(realtime_last_bar) or _rt_ticks > 1:
            # Legacy: last bar only (realtime_ticks>1 implies last-bar multi-pass).
            _rt_first = last_bar_i if n_bars > 0 else None

        visit = evaluator.visit
        reset_plots = evaluator.reset_plots
        finish_bar_plots = evaluator.finish_bar_plots
        strategy_state = evaluator._strategy_state
        pending_orders = strategy_state.pending_orders
        strategy_events = strategy_state._events
        process_pending = getattr(evaluator, "process_pending_orders", None)
        set_defs_locked = True  # first bar unlocks defs; then permanently locked
        # Indicators never read strategy.*[n] — skip 3 list appends per bar.
        snapshot_bar = getattr(strategy_state, "snapshot_bar_series", None) if need_strategy else None
        _rt_enabled = _rt_first is not None
        _hist_n = 0
        prev_close_f: float | None = None

        # Wall-clock circuit breaker for Cloudflare / cron / Pro budgets.
        timed_out = False
        timeout_seconds = getattr(self, "_timeout_seconds", None)
        if timeout_seconds is not None:
            deadline = time.monotonic() + float(timeout_seconds)
        else:
            deadline = None

        _dbg_loop = _dbg_on()
        _dbg_t0 = time.perf_counter() if _dbg_loop else 0.0
        if _dbg_loop:
            _dbg(
                "bar-loop start (one-shot) run_id=%s symbol=%s bars=%d realtime=%s rt_first=%s rt_ticks=%d",
                self._run_id,
                getattr(self, "symbol", "?"),
                n_bars,
                _rt_enabled,
                _rt_first,
                realtime_ticks,
            )
        _n_bars_done = 0
        for bar_index in range(n_bars):
            # Check every 32 bars to keep the hot path cheap.
            if deadline is not None and (bar_index & 31) == 0 and time.monotonic() > deadline:
                timed_out = True
                _n_bars_done = bar_index
                _dbg("bar-loop timed out after %d/%d bars (timeout=%ss)", bar_index, n_bars, timeout_seconds)
                _stats.count("interpret.timeouts")
                break
            o = col_open[bar_index]
            h = col_high[bar_index]
            l = col_low[bar_index]
            c = col_close[bar_index]
            v = col_vol[bar_index]
            _n_bars_done = bar_index + 1
            # Inline current + appendleft (deque / ring view). Skip unused derived.
            open_series.current = o
            open_al(o)
            high_series.current = h
            high_al(h)
            low_series.current = l
            low_al(l)
            close_series.current = c
            close_al(c)
            volume_series.current = v
            volume_al(v)
            # Packed columns are already host-contract floats — no per-bar float().
            if need_hl2:
                hl2_val = (h + l) * 0.5
                hl2_series.current = hl2_val
                hl2_al(hl2_val)
                if sl_hl2 is not None:
                    sl_hl2.append(hl2_val)
            if need_hlc3:
                hlc3_val = (h + l + c) / 3.0
                hlc3_series.current = hlc3_val
                hlc3_al(hlc3_val)
                if sl_hlc3 is not None:
                    sl_hlc3.append(hlc3_val)
            if need_ohlc4:
                ohlc4_val = (o + h + l + c) * 0.25
                ohlc4_series.current = ohlc4_val
                ohlc4_al(ohlc4_val)
                if sl_ohlc4 is not None:
                    sl_ohlc4.append(ohlc4_val)
            if need_tr:
                if prev_close_f is None:
                    tr_val = h - l
                else:
                    tr_val = max(h - l, abs(h - prev_close_f), abs(l - prev_close_f))
                prev_close_f = c
                tr_series.current = tr_val
                tr_al(tr_val)
                if sl_tr is not None:
                    sl_tr.append(tr_val)

            # Append-only chronological lists for ta.* (shared with evaluator.current_series).
            # Cap in-place (del prefix) so pre-bound list refs stay valid (T1).
            # Ring path: current_series is a ChronoTailView — no second write.
            if sl_open is not None:
                sl_open.append(o)
                sl_high.append(h)
                sl_low.append(l)
                sl_close.append(c)
                sl_vol.append(v)
                if _do_series_cap:
                    _hist_n += 1
                    if _hist_n > _series_trim_limit:
                        _hist_n = trim_series_lists(
                            _series_list_refs,
                            keep=series_cap,
                            length_hint=_hist_n,
                        )

            # Per-bar counters / time (series update — do not replace PineSeries refs)
            bar_time = col_time[bar_index]
            context["bar_index"] = bar_index
            # November 2026: aggressor_side is only meaningful on the 1T tick
            # timeframe. Ingest a per-bar dict value there; every other
            # timeframe and any absent/unknown value stays na (never invent).
            _aggr = None
            if str(getattr(tf, "period", "")).strip().upper() == "1T":
                _bar = ohlcv_data[bar_index]
                if isinstance(_bar, dict):
                    _raw = _bar.get("aggressor_side")
                    _aggr = _raw if _raw in (1, 2) else None
            self._aggressor_side = _aggr
            context["aggressor_side"] = _aggr
            time_series.current = bar_time
            time_al(bar_time)
            if need_time_close:
                if bar_index < last_bar_i:
                    time_close = col_time[bar_index + 1] or bar_time
                else:
                    time_close = int(bar_time) + 86_400_000
                time_close_series.current = time_close
                time_close_al(time_close)
            # Lazy calendar: record bar time only; year/month/… fill on first read.
            context.set_bar_time(bar_time)

            is_last = bar_index == last_bar_i
            barstate.isfirst = bar_index == 0
            barstate.islast = is_last
            # Realtime multi-tick on bars in the opt-in window. Historical-only
            # hosts keep the pre-loop isnew/ishistory/isconfirmed/isrealtime
            # defaults and only flip islastconfirmedhistory on the last bar.
            if _rt_enabled:
                bar_rt = bar_index >= _rt_first  # type: ignore[operator]
                n_ticks = _rt_ticks if bar_rt else 1
                if not bar_rt:
                    barstate.isnew = True
                    barstate.ishistory = True
                    barstate.isconfirmed = True
                    barstate.isrealtime = False
                    barstate.islastconfirmedhistory = is_last
            else:
                bar_rt = False
                n_ticks = 1
                if is_last:
                    barstate.islastconfirmedhistory = True

            if has_bid_ask:
                bar = ohlcv_data[bar_index]
                if "bid" in bar:
                    self._bid = bar["bid"]
                if "ask" in bar:
                    self._ask = bar["ask"]
                # Expose the ingested quotes per bar (Feb 2025 feature). Written
                # after ingestion so the current bar's values win; mirrors the
                # compile host-column transport so both backends agree.
                context["bid"] = self._bid
                context["ask"] = self._ask

            # Historical bars: match the compile broker's begin_bar leg-extreme
            # update (before pending fills) so a held trade accumulates bar
            # high/low instead of keeping 0.0/0.0. Realtime ticks handle their
            # own envelopes in the tick loop.
            if need_strategy and not bar_rt:
                evaluator.update_open_trade_extremes(h, l)
            # Broker sim once per bar (before realtime tick re-visits)
            if process_pending is not None and pending_orders:
                try:
                    process_pending(open_=o, high=h, low=l, close=c)
                    # Bar-start fills record events before the per-tick
                    # ``strategy_events.clear()`` — drain them now so they
                    # survive (rollback still trims via _last_open_event_len).
                    if strategy_events is not None:
                        for e in strategy_state.drain_events():
                            d = e.to_dict()
                            d["script_id"] = script_id
                            d["run_id"] = run_id
                            all_events_append(d)
                except Exception as e:
                    eval_ms = (time.perf_counter() - t_eval0) * 1000.0
                    return _attach_logs_profile(
                        _error_payload(
                            _format_exc_message(
                                f"Order fill error at bar {bar_time} (index {bar_index})",
                                e,
                            ),
                            kind=ERROR_KIND_ORDER,
                            exc=e,
                            bar_index=bar_index,
                            bar_time=bar_time,
                        ),
                        total_ms=(time.perf_counter() - t_total0) * 1000.0,
                        bars=n_bars,
                        mode="interpret",
                        parse_ms=parse_ms,
                        eval_ms=eval_ms,
                    )
            # Historical bars: the compile broker applies the bar's extremes
            # again when a fill opens a leg (_update_leg_extremes at leg open),
            # so match that for entries created by this bar-start fill.
            if need_strategy and not bar_rt:
                evaluator.update_open_trade_extremes(h, l)

            # Same bar-open snapshot reuse as the batch loop above.
            rt_snap = _snapshot_realtime_scope(evaluator) if bar_rt and n_ticks > 1 else None
            ta_snap = _snapshot_ta_state(evaluator) if bar_rt and n_ticks > 1 else None
            for tick_i in range(n_ticks):
                tick_hl: tuple[float, float] | None = None
                if bar_rt:
                    # Forming bar in realtime window: isrealtime drives varip RHS re-eval.
                    tick_hl = _apply_feed_forming_bar(ohlcv_data, bar_index, evaluator, data_feed, self.symbol)
                    barstate.isrealtime = True
                    barstate.ishistory = False
                    barstate.isnew = tick_i == 0
                    # Final tick models bar confirmation; earlier ticks unconfirmed.
                    barstate.isconfirmed = tick_i == n_ticks - 1
                    barstate.islastconfirmedhistory = False
                    if need_strategy:
                        fh, fl = _forming_hl(ohlcv_data, bar_index)
                        _ratchet_forming_trails(evaluator, fh, fl)
                        # D-03: trades already open at tick start see this tick
                        # before the fills, so a trade closed by the fill keeps
                        # the exit tick's envelope. Trades opened by the fill
                        # get it in the post-fill apply below.
                        eh, el = tick_hl if tick_hl is not None else (fh, fl)
                        if eh is not None and el is not None:
                            _update_forming_trade_extremes(evaluator, eh, el)

                # Intermediate realtime ticks start from confirmed state:
                # snapshot var scope + TA windows, restore after the visit
                # (varip persists). TA must roll back too: each tick pushes
                # one sample per call site, else the same bar counts N times.
                broker_snap = strategy_state.snapshot() if need_strategy and bar_rt and tick_i < n_ticks - 1 else None

                # Reset per-bar/tick plot index; clear strategy event buffer
                reset_plots()
                if need_strategy and strategy_events:
                    strategy_events.clear()
                # Intra-bar tick path: pending limit/stop orders from earlier
                # bars are re-evaluated against each polled forming bar. The
                # per-tick broker snapshot above rolls unconfirmed fills back;
                # the confirmed tick commits and its events drain after the loop.
                if (
                    need_strategy
                    and bar_rt
                    and n_ticks > 1
                    and process_pending is not None
                    and strategy_state.pending_orders
                ):
                    forming = ohlcv_data[bar_index] if 0 <= bar_index < len(ohlcv_data) else None
                    if isinstance(forming, dict):
                        try:
                            process_pending(
                                open_=forming.get("open"),
                                high=forming.get("high"),
                                low=forming.get("low"),
                                close=forming.get("close"),
                            )
                        except Exception as e:
                            eval_ms = (time.perf_counter() - t_eval0) * 1000.0
                            return _attach_logs_profile(
                                _error_payload(
                                    _format_exc_message(
                                        f"Order fill error at bar {bar_time} (index {bar_index})",
                                        e,
                                    ),
                                    kind=ERROR_KIND_ORDER,
                                    exc=e,
                                    bar_index=bar_index,
                                    bar_time=bar_time,
                                ),
                                total_ms=(time.perf_counter() - t_total0) * 1000.0,
                                bars=n_bars,
                                mode="interpret",
                                parse_ms=parse_ms,
                                eval_ms=eval_ms,
                            )
                # D-03 tick path: apply this tick's envelope after its fills so
                # a trade opened by the fill counts the fill tick's excursion
                # (the pre-fill apply above already covered trades that closed).
                if need_strategy and bar_rt:
                    eh, el = tick_hl if tick_hl is not None else _forming_hl(ohlcv_data, bar_index)
                    if eh is not None and el is not None:
                        _update_forming_trade_extremes(evaluator, eh, el)
                # Always reset TA slots. v4 bare sma/wma, math.sum, and other
                # rolling helpers call ``_ta_next_slot`` even with no ``ta.``
                # in source (gating on ``"ta."`` left those sites all-na).
                if need_cross:
                    evaluator._cross_call_i = 0  # type: ignore[attr-defined]
                evaluator._ta_call_i = 0  # type: ignore[attr-defined]
                evaluator._plot_call_i = 0  # type: ignore[attr-defined]
                # Drop the per-bar PineSeries reversal cache — id-keyed entries
                # from a previous bar must never serve a different series.
                _drop_as_series_cache(evaluator)

                try:
                    visit(tree)
                except Exception as e:
                    # Fail closed: never return empty plots for bar-loop exceptions.
                    eval_ms = (time.perf_counter() - t_eval0) * 1000.0
                    return _attach_logs_profile(
                        _error_payload(
                            _format_exc_message(
                                f"Runtime Error at bar {bar_time} (index {bar_index})",
                                e,
                            ),
                            kind=ERROR_KIND_RUNTIME,
                            exc=e,
                            bar_index=bar_index,
                            bar_time=bar_time,
                        ),
                        total_ms=(time.perf_counter() - t_total0) * 1000.0,
                        bars=n_bars,
                        mode="interpret",
                        parse_ms=parse_ms,
                        eval_ms=eval_ms,
                    )

                if tick_i < n_ticks - 1:
                    # Intermediate realtime tick: roll back var scope + TA
                    # windows to confirmed state (varip persists) and discard
                    # plot cells so series length stays 1 per bar. Broker
                    # fills / pending-book / strategy events roll back too.
                    _restore_realtime_scope(evaluator, rt_snap)
                    _restore_ta_state(evaluator, ta_snap)
                    if broker_snap is not None:
                        strategy_state.restore(broker_snap)
                        fh, fl = _forming_hl(ohlcv_data, bar_index)
                        _ratchet_forming_trails(evaluator, fh, fl)
                        eh, el = tick_hl if tick_hl is not None else (fh, fl)
                        if eh is not None and el is not None:
                            _update_forming_trade_extremes(evaluator, eh, el)
                    _discard_realtime_plot_tick(evaluator)
                    continue

                # Final tick (or sole historical visit): commit bar outputs.
                if snapshot_bar is not None:
                    snapshot_bar()

                # Pad short plot columns for call sites not hit this bar
                finish_bar_plots()

                # Lock function/type/import registration after first bar (O(bars²) guard)
                if set_defs_locked:
                    evaluator._pine_defs_locked = True  # type: ignore[attr-defined]
                    # Keep assigning True is cheap; skip after first for micro-gain
                    set_defs_locked = False

                # Strategy events (empty for pure indicators — skip drain alloc)
                if need_strategy and strategy_events:
                    for ev in strategy_state.drain_events():
                        ev_dict = ev.to_dict()
                        ev_dict["script_id"] = script_id
                        ev_dict["run_id"] = run_id
                        all_events_append(ev_dict)

        # Build multi-series map from columnar plot capture (value cols + once-only meta).
        # Light mode: skip export packing (corpus only needs error vs OK).
        series_map: dict[str, list[Any]] = {}
        plot_meta: dict[str, dict[str, Any]] = {}
        final_series: list[Any] = []
        n_result_bars = n_bars
        if not light_plots:
            value_cols = getattr(evaluator, "_plot_value_cols", None) or []
            meta_list = getattr(evaluator, "_plot_meta_list", None) or []
            bars_done = int(getattr(evaluator, "_plot_bars_done", 0) or 0)
            pack_dirty = bool(getattr(evaluator, "_plot_pack_dirty", False))
            if value_cols:
                n_result_bars = bars_done if bars_done > 0 else len(value_cols[0])
            series_map, plot_meta, final_series = _pack_interpret_plot_columns(
                value_cols,
                meta_list,
                bars_done=bars_done,
                pack_dirty=pack_dirty,
            )

        # Serialize Pine drawing objects (line/label/box) for AXIS overlay.
        # Fast path: skip bar_times materialization + export when registry empty
        # (most indicator scripts never call line/label/box/table/polyline).
        drawings: list[dict] = []
        try:
            from pynescript.ast.evaluator.builtins.drawing import DrawingRegistry

            if not DrawingRegistry.is_empty():
                bar_times = [int(t or 0) for t in col_time]
                drawings = DrawingRegistry.export_for_api(bar_times)
        except Exception:
            drawings = []

        # Alert engine export (alert() + true alertcondition firings) — dual-host H1
        # Skip import + walk when the source never calls alert / alertcondition.
        alerts: list[dict[str, Any]] = []
        alert_conditions: list[dict[str, Any]] = []
        if need_alerts:
            try:
                try:
                    from pynescript.ast.evaluator.builtins.alerts import export_alerts_from_evaluator

                    alerts = list(export_alerts_from_evaluator(evaluator) or [])
                except ImportError:
                    raw = getattr(evaluator, "get_triggered_alerts", None)
                    items = raw() if callable(raw) else getattr(evaluator, "_triggered_alerts", None) or []
                    for a in items or []:
                        if hasattr(a, "to_dict"):
                            alerts.append(a.to_dict())
                        elif isinstance(a, dict):
                            alerts.append(dict(a))
                exp_c = getattr(evaluator, "export_alert_conditions", None)
                if callable(exp_c):
                    alert_conditions = list(exp_c() or [])
            except Exception:
                alerts = []
                alert_conditions = []
            for a in alerts:
                if isinstance(a, dict):
                    a.setdefault("script_id", script_id)
                    a.setdefault("run_id", run_id)

        # Script declaration → AXIS pane routing (indicator default overlay=false)
        decl = getattr(evaluator, "_script_declaration", None)
        overlay = True
        script_name = "plot"
        script_type = "indicator"
        if decl is not None:
            script_type = str(getattr(decl, "script_type", "indicator") or "indicator")
            title = str(getattr(decl, "title", "") or "").strip()
            if title:
                script_name = title
            if hasattr(decl, "overlay"):
                overlay = bool(decl.overlay)
            else:
                kw = getattr(decl, "kwargs", None) or {}
                if "overlay" in kw:
                    overlay = bool(kw["overlay"])
                else:
                    overlay = script_type == "strategy"

        # Drawing GC caps for AXIS (from declaration / DrawingRegistry)
        drawing_limits: dict[str, int] = {}
        try:
            from pynescript.ast.evaluator.builtins.drawing import DrawingRegistry

            drawing_limits = DrawingRegistry.limits_dict()
        except Exception:
            drawing_limits = {}

        # Export input.* declarations for AXIS Script Settings (dedupe by title)
        input_defs: list[dict[str, Any]] = []
        try:
            decls = list(getattr(evaluator, "_input_declarations", None) or [])
            seen_titles: set[str] = set()
            for d in decls:
                if not isinstance(d, dict):
                    continue
                t = str(d.get("title") or "")
                if t and t in seen_titles:
                    continue
                if t:
                    seen_titles.add(t)
                # JSON-safe copy
                safe: dict[str, Any] = {}
                for k, v in d.items():
                    if isinstance(v, (str, int, float, bool)) or v is None:
                        safe[k] = v
                    elif isinstance(v, (list, tuple)):
                        safe[k] = [str(x) if not isinstance(x, (str, int, float, bool, type(None))) else x for x in v]
                    else:
                        safe[k] = str(v)
                input_defs.append(safe)
        except Exception:
            input_defs = []

        eval_ms = (time.perf_counter() - t_eval0) * 1000.0
        total_ms = (time.perf_counter() - t_total0) * 1000.0
        if _dbg_loop:
            _dbg(
                "bar-loop done (one-shot) run_id=%s bars=%d/%d in %.2fms eval=%.2fms (%.1f bars/ms)",
                self._run_id,
                _n_bars_done,
                n_bars,
                (time.perf_counter() - _dbg_t0) * 1000.0,
                eval_ms,
                (_n_bars_done / eval_ms) if eval_ms > 0 else float("inf"),
            )
            _stats.latency("interpret.bar_loop", time.perf_counter() - _dbg_t0)
        _stats.count("interpret.bars", _n_bars_done)
        line_rows = _export_line_profile(evaluator) if profiler else []
        meta_out: dict[str, Any] = {
            "overlay": overlay,
            "script_name": script_name,
            "script_type": script_type,
            "inputs": input_defs,
        }
        if drawing_limits:
            meta_out.update(drawing_limits)
        # request.security honesty: policies when no real HTF / multi-symbol feed
        # (complex_htf_na, chart_passthrough_htf_stub, gaps_lookahead_provided, …).
        try:
            sec_pol = getattr(evaluator, "_request_security_policy", None)
            if not isinstance(sec_pol, dict):
                ctx_ev = getattr(evaluator, "context", None) or {}
                sec_pol = ctx_ev.get("request.security_policy") if isinstance(ctx_ev, dict) else None
            if isinstance(sec_pol, dict) and sec_pol.get("calls"):
                # Shallow JSON-safe copy (counts + first-seen scalars only).
                safe_pol: dict[str, Any] = {
                    "htf_reeval": bool(sec_pol.get("htf_reeval")),
                    "gaps_supported": bool(sec_pol.get("gaps_supported")),
                    "lookahead_supported": bool(sec_pol.get("lookahead_supported")),
                    "calls": int(sec_pol.get("calls") or 0),
                    "notes": list(sec_pol.get("notes") or []),
                    "policies": {},
                }
                raw_pols = sec_pol.get("policies") or {}
                if isinstance(raw_pols, dict):
                    for tag, entry in raw_pols.items():
                        if not isinstance(entry, dict):
                            continue
                        safe_entry: dict[str, Any] = {}
                        for k, v in entry.items():
                            if isinstance(v, (str, int, float, bool)) or v is None:
                                safe_entry[k] = v
                            else:
                                safe_entry[k] = str(v)
                        safe_pol["policies"][str(tag)] = safe_entry
                meta_out["request_security"] = safe_pol
        except Exception as _exc:
            _swallow(_exc, what="serialise request.security policy")
        interpret_out: dict[str, Any] = {
            "plots": final_series,
            "series": series_map,
            "plot_meta": plot_meta,
            "events": all_events,
            "drawings": drawings,
            "alerts": alerts,
            "inputs": input_defs,
            "count": n_result_bars,
            "script_id": script_id,
            "run_id": self._run_id,
            "mode": "interpret",
            "overlay": overlay,
            "script_name": script_name,
            "script_type": script_type,
            "meta": meta_out,
        }
        if alert_conditions:
            interpret_out["alert_conditions"] = alert_conditions
        if timed_out:
            interpret_out["timed_out"] = True
            interpret_out["error"] = "Script execution timed out"
            interpret_out["error_kind"] = ERROR_KIND_RUNTIME
        return _attach_logs_profile(
            interpret_out,
            total_ms=total_ms,
            bars=n_result_bars,
            mode="interpret",
            parse_ms=parse_ms,
            eval_ms=eval_ms,
            lines=line_rows,
        )

    @staticmethod
    def _compile_eligible(source_code: str) -> tuple[bool, str]:
        """Cheap prefilter before attempting compile (auto mode).

        Returns ``(eligible, reason_if_not)``.

        Numba is **not** required for eligibility: object-mode scripts (strategy,
        UDT, map/array heavy) compile to a pure-Python bar loop. Missing Numba
        only fails pure-numeric emit inside ``compile_script`` (auto caches that
        failure for subsequent runs of the same source).
        """
        global _HAS_COMPILER
        if _HAS_COMPILER is False:
            return False, "compiler package unavailable"
        if _HAS_COMPILER is None:
            try:
                import pynescript.compiler.engine  # noqa: F401

                _HAS_COMPILER = True
            except ImportError:
                _HAS_COMPILER = False
                return False, "compiler package unavailable"
        src = source_code or ""
        # Import / request.* need interpreter library + data plumbing
        if _has_top_level_import(src):
            return False, "import statements not supported in compile path"
        if "request." in src:
            return False, "request.* not supported in compile path"
        return True, ""

    @staticmethod
    def _source_cache_key(source_code: str) -> str:
        return hashlib.sha256((source_code or "").encode("utf-8")).hexdigest()

    @staticmethod
    def _is_cacheable_compile_failure(err: str) -> bool:
        """True for deterministic source/environment failures (not bar-data runtime)."""
        e = (err or "").strip()
        if not e:
            return False
        # Data-dependent execution failures must not poison auto forever.
        if e.startswith("Compiled Runtime Error"):
            return False
        if e.startswith("Compile Error"):
            return True
        if e.startswith("Compile mode unavailable"):
            return True
        low = e.lower()
        if "numba" in low and ("required" in low or "not installed" in low):
            return True
        return False

    @staticmethod
    def _remember_compile_failure(cache_key: str, reason: str) -> None:
        if not cache_key or not reason:
            return
        if len(_HOST_COMPILE_FAIL_CACHE) >= _HOST_COMPILE_FAIL_CACHE_MAX and cache_key not in _HOST_COMPILE_FAIL_CACHE:
            try:
                _HOST_COMPILE_FAIL_CACHE.pop(next(iter(_HOST_COMPILE_FAIL_CACHE)))
            except StopIteration as _exc:
                _swallow(_exc)
        _HOST_COMPILE_FAIL_CACHE[cache_key] = reason

    def _run_auto(
        self,
        source_code: str,
        ohlcv_data: list[dict],
        data_feed=None,
        data_provider=None,
        inputs: dict | None = None,
        timeout_seconds: float | None = None,
        libraries: list[dict[str, Any]] | None = None,
        *,
        realtime_last_bar: bool = False,
        realtime_ticks: int = 1,
        realtime_bars: int = 0,
        realtime_from_bar: int | None = None,
    ) -> dict:
        """Try compile; fall back to interpret on eligibility fail or any error.

        Sets ``auto_backend`` to ``compile`` or ``interpret``. On fallback, sets
        ``compile_fallback_reason`` to a stable human-readable string.

        **Does not** compare plot values and switch backends on mismatch — that
        would hide packing/kernel bugs. Value parity is measured by the harness
        with explicit ``mode=interpret`` vs ``mode=compile``.
        """
        # Compile path does not apply input.* overrides — prefer full host semantics.
        if inputs:
            result = self.run(
                source_code,
                ohlcv_data,
                data_feed=data_feed,
                data_provider=data_provider,
                mode="interpret",
                inputs=inputs,
                timeout_seconds=timeout_seconds,
                libraries=libraries,
                realtime_last_bar=realtime_last_bar,
                realtime_ticks=realtime_ticks,
                realtime_bars=realtime_bars,
                realtime_from_bar=realtime_from_bar,
            )
            if isinstance(result, dict):
                result["mode"] = result.get("mode") or "interpret"
                result["auto_backend"] = "interpret"
                result["compile_fallback_reason"] = "input.* overrides require interpret path"
            return result

        src_key = self._source_cache_key(source_code)
        prior_fail = _HOST_COMPILE_FAIL_CACHE.get(src_key)
        if prior_fail is not None:
            eligible, reason = False, prior_fail
        else:
            eligible, reason = self._compile_eligible(source_code)
        _dbg(
            "auto: eligibility src=%s eligible=%s reason=%s (cached_failure=%s)",
            src_key[:12],
            eligible,
            reason,
            prior_fail is not None,
        )
        _stats.count("compile.eligibility", dim="eligible" if eligible else "ineligible")

        compile_err: str | None = reason or None
        if eligible:
            compiled_result = self._run_compiled(
                source_code,
                ohlcv_data,
                libraries=libraries,
                data_feed=data_feed,
                data_provider=data_provider,
                realtime_last_bar=realtime_last_bar,
                realtime_ticks=realtime_ticks,
                realtime_bars=realtime_bars,
                realtime_from_bar=realtime_from_bar,
            )
            if "error" not in compiled_result:
                _HOST_COMPILE_FAIL_CACHE.pop(src_key, None)
                compiled_result["mode"] = "compile"
                compiled_result["auto_backend"] = "compile"
                _dbg("auto: using compile backend src=%s", src_key[:12])
                return compiled_result
            compile_err = str(compiled_result.get("error") or "compile failed")
            _dbg("auto: compile backend error, falling back to interpret src=%s: %s", src_key[:12], compile_err)
            if self._is_cacheable_compile_failure(compile_err):
                self._remember_compile_failure(src_key, compile_err)
        elif reason and self._is_cacheable_compile_failure(reason):
            self._remember_compile_failure(src_key, reason)

        _dbg("auto: interpret fallback src=%s reason=%s", src_key[:12], compile_err)

        # Interpret fallback (full host semantics)
        result = self.run(
            source_code,
            ohlcv_data,
            data_feed=data_feed,
            data_provider=data_provider,
            mode="interpret",
            inputs=inputs,
            timeout_seconds=timeout_seconds,
            libraries=libraries,
            realtime_last_bar=realtime_last_bar,
            realtime_ticks=realtime_ticks,
            realtime_bars=realtime_bars,
            realtime_from_bar=realtime_from_bar,
        )
        if isinstance(result, dict):
            result["mode"] = result.get("mode") or "interpret"
            result["auto_backend"] = "interpret"
            if compile_err:
                result["compile_fallback_reason"] = compile_err
        return result

    def _run_compiled(
        self,
        source_code: str,
        ohlcv_data: list[dict],
        *,
        libraries: list[dict[str, Any]] | None = None,
        data_feed: Any = None,
        data_provider: Any = None,
        realtime_last_bar: bool = False,
        realtime_ticks: int = 1,
        realtime_bars: int = 0,
        realtime_from_bar: int | None = None,
    ) -> dict:
        """Execute via Numba numeric or pure-Python object-mode bar loop.

        Numba is required only for pure-numeric scripts; object-mode (strategy,
        collections, drawings) works without it. Host caches successful
        ``CompiledScript`` values by raw-source sha256.

        Realtime window kwargs match :meth:`Runtime.run`. Numeric nopython
        stays historical; an active window re-emits object mode so the tick
        loop can honor ``var`` / ``varip`` / ``barstate`` / ``once`` and
        ``DataFeed.poll_ohlcv`` when *data_feed* is set. *data_provider* is
        forwarded to object-mode HTF ``request.security`` (same as interpret).
        """
        t_total0 = time.perf_counter()
        _clear_pine_logger()
        n_bars_hint = len(ohlcv_data) if ohlcv_data else 0
        _dbg(
            "compile: enter run_id=%s symbol=%s bars=%d",
            self._run_id,
            getattr(self, "symbol", "?"),
            n_bars_hint,
        )
        _stats.count("compile.attempts")

        try:
            from pynescript.compiler.engine import compile_script
        except ImportError as e:
            return _attach_logs_profile(
                _error_payload(
                    _format_exc_message("Compile mode unavailable", e),
                    kind=ERROR_KIND_COMPILE,
                    exc=e,
                ),
                total_ms=(time.perf_counter() - t_total0) * 1000.0,
                bars=n_bars_hint,
                mode="compile",
            )

        if not ohlcv_data:
            return _attach_logs_profile(
                {"plots": [], "events": [], "count": 0, "mode": "compile", "series": {}},
                total_ms=(time.perf_counter() - t_total0) * 1000.0,
                bars=0,
                mode="compile",
            )

        # Host short-circuit: raw-source hash → CompiledScript (skips sanitize on hit).
        cache_key = self._source_cache_key(source_code)
        script_id = cache_key[:16]
        compiled = None if libraries else _HOST_COMPILE_CACHE.get(cache_key)
        was_cached = compiled is not None

        t_compile0 = time.perf_counter()
        if compiled is None:
            try:
                compiled = compile_script(source_code, libraries=libraries)
            except Exception as e:
                compile_ms = (time.perf_counter() - t_compile0) * 1000.0
                _dbg("compile: FAILED src=%s in %.2fms: %s", cache_key[:12], compile_ms, e)
                _stats.count("compile.errors")
                # Parse failures inside compile_script are typed as CompileEmitError
                # with a "parse failed:" prefix (or a SyntaxError cause). Surface
                # them as error_kind=parse so interpret/compile agree on garbage input.
                cause = e.__cause__ if isinstance(getattr(e, "__cause__", None), BaseException) else None
                is_parse = (
                    "parse failed" in str(e).lower() or isinstance(cause, SyntaxError) or isinstance(e, SyntaxError)
                )
                kind = ERROR_KIND_PARSE if is_parse else ERROR_KIND_COMPILE
                prefix = "Parse Error" if is_parse else "Compile Error"
                return _attach_logs_profile(
                    _error_payload(
                        _format_exc_message(prefix, cause if (is_parse and cause is not None) else e),
                        kind=kind,
                        exc=cause if (is_parse and cause is not None) else e,
                    ),
                    total_ms=(time.perf_counter() - t_total0) * 1000.0,
                    bars=n_bars_hint,
                    mode="compile",
                    parse_ms=compile_ms,
                    eval_ms=0.0,
                )
            if not libraries:
                if len(_HOST_COMPILE_CACHE) >= _HOST_COMPILE_CACHE_MAX:
                    try:
                        _HOST_COMPILE_CACHE.pop(next(iter(_HOST_COMPILE_CACHE)))
                    except StopIteration as _exc:
                        _swallow(_exc)
                _HOST_COMPILE_CACHE[cache_key] = compiled
                _HOST_COMPILE_FAIL_CACHE.pop(cache_key, None)
        compile_ms = (time.perf_counter() - t_compile0) * 1000.0
        _dbg(
            "compile: %s src=%s script_id=%s in %.2fms host_cache_entries=%d",
            "HIT" if was_cached else "MISS",
            cache_key[:12],
            script_id,
            compile_ms,
            len(_HOST_COMPILE_CACHE),
        )
        _stats.count("compile.host_cache", dim="hit" if was_cached else "miss")
        _stats.latency("compile.total", compile_ms / 1000.0)
        _stats.set_gauge("compile.host_cache_entries", len(_HOST_COMPILE_CACHE))

        # Single-pass float64 packing — same defaults as interpret (_pack_ohlcv_columns).
        try:
            opens, highs, lows, closes, volumes, times = _ohlcv_pack_cached(ohlcv_data)
        except Exception as e:
            return _attach_logs_profile(
                _error_payload(
                    _format_exc_message("Data Error packing OHLCV", e),
                    kind=ERROR_KIND_DATA,
                    exc=e,
                ),
                total_ms=(time.perf_counter() - t_total0) * 1000.0,
                bars=n_bars_hint,
                mode="compile",
                parse_ms=compile_ms,
                eval_ms=0.0,
            )

        t_run0 = time.perf_counter()
        try:
            try:
                from pynescript.compiler.numba_builtins import set_chart_identity
                from pynescript.compiler.numba_builtins import set_chart_timeframe

                set_chart_identity(
                    ticker=getattr(self._syminfo, "ticker", None) or self.symbol,
                    tickerid=getattr(self._syminfo, "tickerid", None) or self.symbol,
                    prefix=getattr(self._syminfo, "prefix", "") or "",
                    timezone=getattr(self._syminfo, "timezone", None) or "UTC",
                )
                set_chart_timeframe(getattr(self, "timeframe", None))
            except Exception as _exc:
                _swallow(_exc, what="set chart identity for the compiled script")
            n_bars_run = len(closes) if closes is not None else 0
            rt_first, rt_ticks = _resolve_realtime_first(
                n_bars_run,
                realtime_ticks=realtime_ticks,
                realtime_bars=realtime_bars,
                realtime_from_bar=realtime_from_bar,
                realtime_last_bar=realtime_last_bar,
            )
            if rt_first is not None and not compiled.object_mode:
                # Realtime window on a numeric-compiled script: re-emit as object
                # mode via the engine's cache-backed shared instance instead of a
                # fresh use_cache=False transpile per call. The re-emit is a pure
                # function of the source; per-run mutable state (module-level
                # __alerts / __alert_fire_bars) is rebound in the
                # execute_script_compiled prologue since v63, so sharing the
                # cached instance across runs is safe.
                compiled = compiled._object_mode_for_realtime()
            extra_columns = (
                _host_extra_columns(ohlcv_data, getattr(self, "timeframe", None), compiled.host_column_names)
                if compiled.host_column_names
                else None
            )
            series_map = compiled.run(
                opens,
                highs,
                lows,
                closes,
                volumes,
                time=times,
                rt_first=rt_first,
                rt_ticks=rt_ticks,
                data_feed=data_feed,
                feed_symbol=str(getattr(self, "symbol", "") or ""),
                data_provider=data_provider,
                extra_columns=extra_columns,
            )
        except Exception as e:
            run_ms = (time.perf_counter() - t_run0) * 1000.0
            # Object-mode tick order fills raise StrategyOrderError so the
            # payload kind matches the interpret tick path (ERROR_KIND_ORDER)
            # instead of the generic compiled-runtime kind.
            from pynescript.compiler.strategy_broker import StrategyOrderError

            is_order_error = isinstance(e, StrategyOrderError)
            return _attach_logs_profile(
                _error_payload(
                    _format_exc_message(
                        "Order fill error" if is_order_error else "Compiled Runtime Error",
                        e,
                    ),
                    kind=ERROR_KIND_ORDER if is_order_error else ERROR_KIND_RUNTIME,
                    exc=e,
                ),
                total_ms=(time.perf_counter() - t_total0) * 1000.0,
                bars=n_bars_hint,
                mode="compile",
                parse_ms=compile_ms,
                eval_ms=run_ms,
            )
        run_ms = (time.perf_counter() - t_run0) * 1000.0
        _dbg(
            "compile: executed src=%s bars=%d run=%.2fms compile=%.2fms object_mode=%s nopython_fallback=%s plots=%d",
            cache_key[:12],
            n_bars_hint,
            run_ms,
            compile_ms,
            getattr(compiled, "object_mode", None),
            getattr(compiled, "nopython_fallback_reason", None),
            len(series_map) if isinstance(series_map, dict) else 0,
        )
        _stats.latency("compile.run", run_ms / 1000.0)

        drawings: list[Any] = []
        events: list[Any] = []
        alerts: list[Any] = []
        json_series: dict[str, list[Any]] = {}
        raw_alerts: Any = None
        if isinstance(series_map, dict):
            # Read meta keys without mutating the map (safe if engine reuses dicts).
            drawings = series_map.get("__drawings", []) or []
            events = series_map.get("__events", []) or []
            raw_alerts = series_map.get("__alerts")

            # JSON-safe series map (numpy NaN → null). Dominant host wrap cost after pack.
            _to_json = _series_values_jsonable
            for k, v in series_map.items():
                ks = k if isinstance(k, str) else str(k)
                if ks.startswith("__"):
                    continue
                if type(ks) is str:
                    ks = intern(ks)
                json_series[ks] = _to_json(v)
        elif series_map is not None:
            raw_alerts = getattr(series_map, "__alerts", None)
        if isinstance(raw_alerts, list):
            alerts = [a for a in raw_alerts if isinstance(a, dict)]
        elif isinstance(raw_alerts, dict):
            if "message" in raw_alerts:
                alerts = [raw_alerts]
            else:
                inner = raw_alerts.get("alerts") or raw_alerts.get("items") or raw_alerts.get("__alerts") or []
                alerts = [a for a in inner if isinstance(a, dict)] if isinstance(inner, list) else []
        elif raw_alerts is not None:
            inner = getattr(raw_alerts, "alerts", None)
            if inner is None:
                inner = getattr(raw_alerts, "__alerts", None)
            try:
                seq = inner if inner is not None else raw_alerts
                alerts = [a for a in seq if isinstance(a, dict)]
            except TypeError:
                alerts = []

        # Compile-path GC: __drawings is append-only; trim by declaration caps
        # parsed from source (defaults 50). Interpret path GCs in DrawingRegistry.
        drawing_limits: dict[str, int] = {
            "max_lines_count": 50,
            "max_labels_count": 50,
            "max_boxes_count": 50,
            "max_polylines_count": 50,
        }
        try:
            from pynescript.ast.evaluator.builtins.drawing import DrawingRegistry

            _hard = {
                "max_lines_count": 500,
                "max_labels_count": 500,
                "max_boxes_count": 500,
                "max_polylines_count": 100,
            }
            for _key, _cap in _hard.items():
                _m = re.search(rf"\b{_key}\s*=\s*(\d+)", source_code or "")
                if _m:
                    try:
                        _n = int(_m.group(1))
                        drawing_limits[_key] = max(1, min(_cap, _n))
                    except (TypeError, ValueError) as _exc:
                        _swallow(_exc)
            if isinstance(drawings, list) and drawings:
                # Fold line.set_* / label.set_* onto handles before GC + JSON
                drawings = DrawingRegistry.fold_compile_drawing_mutations(drawings)
                drawings = DrawingRegistry.gc_exported_drawings(drawings, drawing_limits)
        except Exception as _exc:
            _swallow(_exc)

        # Lift compile __drawings visual events (bgcolor/plotshape/plotchar/plotarrow)
        # into titled series keys so interpret↔compile key sets align (Agent 07 helper).
        header = _parse_script_header_fields(source_code)
        plot_meta = _compile_plot_meta(json_series)
        _stamp_compile_plot_kinds(plot_meta, compiled.plot_titles, compiled.plot_kinds)
        _stamp_compile_plot_attrs(plot_meta, getattr(compiled, "plot_attrs", None))
        _backfill_plot_meta_from_drawings(plot_meta, drawings)
        _stamp_compile_fill_edges(plot_meta, json_series)
        _n_visual = int(n_bars_hint or 0) or len(ohlcv_data or ())
        if isinstance(drawings, list) and drawings and _n_visual > 0:
            try:
                from pynescript.ast.evaluator.builtins.plotting import merge_visual_series_from_drawings

                merge_visual_series_from_drawings(
                    json_series,
                    drawings,
                    _n_visual,
                    plot_meta=plot_meta,
                )
            except Exception as _exc:
                _swallow(_exc, what="merge drawing series into compiled plots")
            # Geometry-only AXIS payload — same shape as interpret export_for_api.
            try:
                bar_times = [int(t or 0) for t in (times if times is not None else [])]
                drawings = DrawingRegistry.export_compile_events_for_api(drawings, bar_times)
            except Exception:
                drawings = []

        # Primary plot series (first numeric plot) as list for frontend compatibility
        final_series: list = next(iter(json_series.values()), []) if json_series else []

        # Stamp script/run ids on strategy events (skip when empty — pure indicators)
        if events:
            rid = self._run_id
            for ev in events:
                if isinstance(ev, dict):
                    ev.setdefault("script_id", script_id)
                    ev.setdefault("run_id", rid)
        if alerts:
            rid = self._run_id
            for a in alerts:
                if isinstance(a, dict):
                    a.setdefault("script_id", script_id)
                    a.setdefault("run_id", rid)

        # Series envelope parity with interpret: declaration fields.
        # Style/color for compile is best-effort (engine does not export per-plot meta).
        # input.* is not executed on this path; fold literal declarations so
        # the result still lists them (overrides stay interpret-only).
        input_defs: list[dict[str, Any]] = []
        try:
            from pynescript.ast.evaluator.builtins.input import collect_input_declarations

            input_defs = collect_input_declarations(source_code or "")
        except Exception as _exc:
            _swallow(_exc, what="collect compile input declarations")
            input_defs = []
        meta_out: dict[str, Any] = {
            "overlay": header["overlay"],
            "script_name": header["script_name"],
            "script_type": header["script_type"],
            "inputs": input_defs,
            "plot_meta": plot_meta,
        }
        meta_out.update(drawing_limits)

        # Do NOT return generated_code by default — large scripts + cold Numba make
        # JSON responses multi-MB and can trip AXIS/gunicorn timeouts. Opt-in via
        # PYNESCRIPT_RETURN_GENERATED_CODE=1 for debugging.
        out: dict[str, Any] = {
            "plots": final_series,
            "series": json_series,
            "plot_meta": plot_meta,
            "drawings": drawings if isinstance(drawings, list) else list(drawings or []),
            "events": events if isinstance(events, list) else list(events or []),
            "alerts": alerts if isinstance(alerts, list) else list(alerts or []),
            "inputs": input_defs,
            "count": len(ohlcv_data),
            "script_id": script_id,
            "run_id": self._run_id,
            "mode": "compile",
            "object_mode": compiled.object_mode,
            "overlay": header["overlay"],
            "script_name": header["script_name"],
            "script_type": header["script_type"],
            "compile_ms": round(compile_ms, 2),
            "run_ms": round(run_ms, 2),
            "compile_cached": was_cached,
            "meta": meta_out,
        }
        # Engine nopython → object recovery (still compile backend; not interpret fallback)
        nopython_reason = getattr(compiled, "nopython_fallback_reason", None)
        if nopython_reason:
            out["nopython_fallback_reason"] = nopython_reason
        if os.environ.get("PYNESCRIPT_RETURN_GENERATED_CODE", "").strip() in {"1", "true", "yes"}:
            out["generated_code"] = compiled.generated_code
        # Best-effort: map compile → parse_ms, bar loop → eval_ms.
        return _attach_logs_profile(
            out,
            total_ms=(time.perf_counter() - t_total0) * 1000.0,
            bars=len(ohlcv_data),
            mode="compile",
            parse_ms=compile_ms,
            eval_ms=run_ms,
        )
