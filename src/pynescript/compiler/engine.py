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

"""Pine → Numba compile-and-run engine.

Pipeline
--------
::

    source → (memory LRU hit by raw or sanitized sha256)
           → sanitize_corpus_source (best-effort; miss path only)
           → (optional disk source→IR index hit)
           → parse + CompilerVisitor.transpile
           → (IR LRU hit → share warm execute)
           → exec / import disk module → execute_script_compiled
           → (numeric) warm-up njit; on TypingError → re-emit object mode
           → CompiledScript (run: leftover nopython TypingError → object mode once)

Entry points
------------
- :func:`transpile` — parse + emit source string only (no exec / JIT).
- :func:`compile_script` — full pipeline + LRU cache (sha256 of source).
- :func:`run_script` — one-shot compile + :meth:`CompiledScript.run`.
- :func:`prewarm_numba_builtins` / :func:`prewarm_scripts` — host cold-start hooks.
- :func:`ensure_compile_cache_dir` / :func:`compile_deploy_config` — deploy knobs.
- :class:`CompiledScript` — holds generated code and the callable.

Interpret vs compile contracts
------------------------------
- **Input OHLCV**: equal-length float64 series (lists coerced). Missing volume →
  ones. Mismatched lengths → ``ValueError("OHLCV arrays must have the same length")``.
- **Return shape** (``CompiledScript.run``):
  - Numeric mode: ``dict[plot_title, float64 ndarray]`` (from a plot tuple; titles
    come from ``CompilerVisitor.plots``).
  - Object mode: same plot keys **plus** optional ``__drawings`` (list of event
    dicts), and when strategy is used ``__events``, ``__position_size``,
    ``__netprofit``, ``__equity``.
  - Bare / legacy mappings may also carry other ``__*`` strategy scalars.
- **Numba**: required only for pure-numeric mode. Object mode is pure Python +
  numpy (still faster than AST interpret). Missing numba on a numeric emit raises
  :class:`CompileNumbaRequiredError`.
- **Errors**: empty emit / missing ``execute_script_compiled`` →
  :class:`CompileEmitError` / :class:`CompileLoadError`. nopython failures
  during warm-up **or the first real run** are **not** raised to the host; the
  engine re-emits object mode and records
  :attr:`CompiledScript.nopython_fallback_reason`. Dummy-OHLCV warm-up can miss
  typing that only appears on production bars; ``CompiledScript.run`` recovers
  once. Non-nopython warm-up errors stay deferred. If object-mode recovery
  also fails, that error (or the original) is raised.
- **Sanitize-on-compile**: scraped corpus chrome is stripped via
  ``pynescript.util.corpus_sanitize.sanitize_corpus_source`` (same policy as
  interpret paths). Failures keep the raw source. Cache is probed by **raw**
  hash first so warm hits skip sanitize entirely.

Cache
-----
- In-process source LRU (max 128) keyed by sha256 of **raw and/or sanitized**
  source (dual-key when they differ).
- Secondary IR cache (max 64) keyed by sha256 of **generated Python** so
  comment-only source variants reuse the same warm njit callable.
- Optional **disk** module cache (default on; ``PYNE_COMPILE_DISK_CACHE=0`` to
  disable): writes generated modules under ``PYNE_COMPILE_CACHE_DIR`` or
  ``$XDG_CACHE_HOME/pynescript/compile`` so ``@numba.njit(cache=True)`` can
  reuse machine code across process restarts. :func:`clear_compile_cache`
  clears in-process maps only; :func:`clear_disk_compile_cache` removes disk
  IR/index files (and that tree's ``__pycache__``).
- **Numba function cache** (``.nbi`` / ``.nbc``): written next to
  :mod:`pynescript.compiler.numba_builtins` under
  ``…/compiler/__pycache__/`` and under the disk IR ``__pycache__/`` when
  generated modules use ``@numba.njit(cache=True)``. Truncated/corrupt files
  raise ``EOFError`` / ``pickle.UnpicklingError`` on load; the engine purges
  those artifacts and recompiles instead of failing the script. Manual clear::

      from pynescript.compiler import clear_numba_function_caches, clear_disk_compile_cache
      clear_numba_function_caches()
      clear_disk_compile_cache()
      # or: rm -rf ~/.cache/pynescript/compile \\
      #        src/pynescript/compiler/__pycache__/numba_builtins*.nb*

- Host prewarm (default on via ``PYNE_COMPILE_PREWARM=1``): call
  :func:`prewarm_numba_builtins` / :func:`prewarm_scripts` or Pro API
  ``POST /compile/prewarm`` so the first user request is warm.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import pickle
import re
import sys
import tempfile
import threading
import time

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np

from pynescript import stats as _stats
from pynescript.ast.helper import parse
from pynescript.ast.helper import prewarm_parser
from pynescript.compiler.compiler import CompilerVisitor
from pynescript.debug import scoped_debug
from pynescript.host_columns import host_column_names_from_code


try:
    import numba  # noqa: F401

    _HAS_NUMBA = True
except ImportError:  # pragma: no cover
    _HAS_NUMBA = False

_log = logging.getLogger(__name__)

#: Emit one debug line for this module when ``PYNE_DEBUG`` is enabled.
_dbg = scoped_debug(__name__, _log)


# ---------------------------------------------------------------------------
# Typed exceptions (fail closed / surface cleanly — no silent wrong results)
# ---------------------------------------------------------------------------


class CompileError(RuntimeError):
    """Base class for compile-pipeline failures.

    Hosts (``mode=auto``) catch this family and set ``compile_fallback_reason``.
    Subclasses keep messages stable enough for tests and UI strings.
    """


class CompileEmitError(CompileError):
    """Parser/visitor produced empty or unusable generated code."""


class CompileLoadError(CompileError):
    """Generated module exec/import failed or entry point missing."""


class CompileNumbaRequiredError(CompileError):
    """Numeric mode needs Numba but it is not installed."""


class CompileWarmupError(CompileError):
    """Reserved for forced warm-up failure surfacing (not used for nopython fallback)."""


# LRU cache: source sha256 → CompiledScript
_COMPILE_CACHE: OrderedDict[str, Any] = OrderedDict()
_COMPILE_CACHE_MAX = 128
# Secondary: generated-code sha256 → CompiledScript (share JIT across sources)
_IR_CACHE: OrderedDict[str, Any] = OrderedDict()
_IR_CACHE_MAX = 64
# Library-key digest memo: bounded separately from the compile cache because
# each key retains the full script + library source strings (a 5 MB request
# body would otherwise pin ~640 MB at the compile-cache size).
_LIBRARY_KEY_CACHE_MAX = 32
# Tertiary: transient realtime object-mode re-emit (source sha256 → CompiledScript).
# ``CompiledScript._object_mode_for_realtime`` re-emits a numeric script as object
# mode for an active realtime window. The emit is pure and identical across ticks,
# so it is cached instead of re-transpiling per tick. Bounded like ``_IR_CACHE``
# (reuses ``_IR_CACHE_MAX``) and separate from ``_COMPILE_CACHE`` so the numeric
# entry stays numeric for historical runs.
_OBJECT_MODE_RT_CACHE: OrderedDict[str, Any] = OrderedDict()
# gthread workers compile concurrently; the LRU move/pop/set sequences are not
# atomic across bytecodes. One lock covers all three process-local caches.
_CACHE_LOCK = threading.RLock()
_BUILTINS_WARMED = False

# Disk index schema version (bump when metadata layout changes)
# Bump when generated IR semantics change so source→IR disk index is invalidated
# (source hash alone is stable across compiler fixes, e.g. fill() series keys).
# v5: strategy series history + Pine na-aware ==/!=
_DISK_META_VERSION = 68  # v65: time()/time_close() bucket a coarser timeframe or raise; v66: na/negative history, deferred var, array index, covariance, dayofyear; v67: host columns in execute signature; v68: time()/time_close() bars_back + timeframe_bars_back
_NJIT_CACHE_FALSE = "@numba.njit(cache=False)"
_NJIT_CACHE_TRUE = "@numba.njit(cache=True)"


def has_numba() -> bool:
    """Return whether Numba is importable in this process.

    Numeric compile mode requires Numba. Object mode (UDT/map/drawing/strategy)
    does not. Callers use this for capability checks before advertising compile.
    """
    return _HAS_NUMBA


def clear_compile_cache() -> None:
    """Drop all **in-process** cached compiled scripts (tests / hot-reload).

    Does **not** remove the optional on-disk module cache — use
    :func:`clear_disk_compile_cache` for that. Also drops the library-key
    digest memo (:func:`_library_cache_key_digest`) so hot-reload releases
    retained library source strings.
    """
    with _CACHE_LOCK:
        _COMPILE_CACHE.clear()
        _IR_CACHE.clear()
        _OBJECT_MODE_RT_CACHE.clear()
    _library_cache_key_digest.cache_clear()


def clear_disk_compile_cache() -> None:
    """Remove generated modules / source index under the disk cache directory.

    Best-effort; missing directory is a no-op. Clears ``.py`` / ``.json`` and
    that tree's ``__pycache__`` (including Numba ``.nbi``/``.nbc`` written for
    disk IR modules). Does **not** clear :mod:`numba_builtins` function caches
    outside this tree — use :func:`clear_numba_function_caches` for those.
    """
    try:
        root = _disk_cache_dir()
    except Exception as exc:  # pragma: no cover
        _log.debug("disk cache dir resolve failed: %s", exc)
        return
    if not root.is_dir():
        return
    for path in root.iterdir():
        try:
            if path.is_file() and (path.suffix in {".py", ".json", ".tmp"} or path.name.endswith(".py.tmp")):
                path.unlink(missing_ok=True)
            elif path.is_dir() and path.name == "__pycache__":
                for child in path.iterdir():
                    child.unlink(missing_ok=True)
                path.rmdir()
        except OSError as exc:
            _log.debug("disk cache unlink %s failed: %s", path, exc)


def _numba_function_cache_dirs() -> list[Path]:
    """Directories where Numba may write ``.nbi`` / ``.nbc`` for our JIT code."""
    dirs: list[Path] = []
    try:
        # InTreeCacheLocator: …/compiler/__pycache__/numba_builtins.*.nb{i,c}
        from pynescript.compiler import numba_builtins as nb

        nb_path = getattr(nb, "__file__", None)
        if nb_path:
            dirs.append(Path(nb_path).resolve().parent / "__pycache__")
    except Exception as exc:  # pragma: no cover
        _log.debug("numba_builtins cache dir resolve failed: %s", exc)
    try:
        # Disk IR modules with @njit(cache=True) rewrite
        dirs.append(_disk_cache_dir() / "__pycache__")
    except Exception as exc:  # pragma: no cover
        _log.debug("disk IR numba cache dir resolve failed: %s", exc)
    # De-dupe while preserving order
    seen: set[str] = set()
    out: list[Path] = []
    for d in dirs:
        key = str(d)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def clear_numba_function_caches() -> int:
    """Remove Numba ``.nbi`` / ``.nbc`` function-cache files under known dirs.

    Targets:

    - ``…/pynescript/compiler/__pycache__/`` (``numba_builtins`` kernels with
      ``@numba.njit(cache=True)``)
    - ``~/.cache/pynescript/compile/__pycache__/`` (disk IR modules rewritten
      to ``cache=True``)

    Used for ops after code changes and by the engine when pickle load fails
    with ``EOFError`` / ``UnpicklingError`` (truncated cache). Returns the
    number of files unlinked (best-effort).
    """
    removed = 0
    for cache_dir in _numba_function_cache_dirs():
        if not cache_dir.is_dir():
            continue
        try:
            children = list(cache_dir.iterdir())
        except OSError as exc:
            _log.debug("numba cache list %s failed: %s", cache_dir, exc)
            continue
        for path in children:
            name = path.name
            if not (name.endswith(".nbi") or name.endswith(".nbc")):
                continue
            try:
                path.unlink(missing_ok=True)
                removed += 1
            except OSError as exc:
                _log.debug("numba cache unlink %s failed: %s", path, exc)
    return removed


def _is_numba_cache_corruption(exc: BaseException) -> bool:
    """True when *exc* looks like a truncated / unreadable Numba disk cache.

    Numba loads ``.nbi``/``.nbc`` via pickle; incomplete files raise
    ``EOFError: Ran out of input`` or ``pickle.UnpicklingError``.
    """
    if isinstance(exc, EOFError):
        return True
    if isinstance(exc, pickle.UnpicklingError):
        return True
    # Some wrappers re-raise as RuntimeError with the original message.
    name = type(exc).__name__
    if name in ("UnpicklingError", "EOFError"):
        return True
    msg = str(exc)
    if "Ran out of input" in msg:
        return True
    if "pickle data was truncated" in msg:
        return True
    if "UnpicklingError" in msg and ("pickle" in msg.lower() or "truncated" in msg):
        return True
    return False


def _call_with_numba_cache_recovery(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Invoke *fn*; on Numba cache pickle failure, purge ``.nb*`` and retry once."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        if not _is_numba_cache_corruption(exc):
            raise
        n = clear_numba_function_caches()
        _log.warning(
            "corrupt Numba function cache (%s: %s); purged %d file(s) and recompiling",
            type(exc).__name__,
            exc,
            n,
        )
        return fn(*args, **kwargs)


def _env_truthy(name: str, default: str = "1") -> bool:
    """Parse common env flags; empty / 0 / false / no / off → False."""
    v = os.environ.get(name, default)
    if v is None:
        v = default
    return str(v).strip().lower() not in {"0", "false", "no", "off", ""}


def compile_cache_stats() -> dict[str, Any]:
    """Return in-process cache sizes and prewarm / disk flags (diagnostics)."""
    disk_on = _disk_cache_enabled()
    lib_info = _library_cache_key_digest.cache_info()
    return {
        "source_entries": len(_COMPILE_CACHE),
        "source_max": _COMPILE_CACHE_MAX,
        "ir_entries": len(_IR_CACHE),
        "ir_max": _IR_CACHE_MAX,
        "library_key_entries": lib_info.currsize,
        "library_key_max": _LIBRARY_KEY_CACHE_MAX,
        "library_key_hits": lib_info.hits,
        "library_key_misses": lib_info.misses,
        "builtins_warmed": _BUILTINS_WARMED,
        "disk_cache_enabled": disk_on,
        "disk_cache_dir": str(_disk_cache_dir()) if disk_on else None,
        "prewarm_enabled": prewarm_enabled(),
        "has_numba": _HAS_NUMBA,
    }


def compile_deploy_config() -> dict[str, Any]:
    """Stable deploy knobs for health / ops (no secrets).

    Defaults favor production warm-compile: disk IR cache **on**, host prewarm
    **on** (soft-fail without Numba). Operators opt out via env flags.
    """
    return {
        "disk_cache_enabled": _disk_cache_enabled(),
        "disk_cache_dir": str(_disk_cache_dir()) if _disk_cache_enabled() else None,
        "prewarm_enabled": prewarm_enabled(),
        "has_numba": _HAS_NUMBA,
        "source_cache_max": _COMPILE_CACHE_MAX,
        "ir_cache_max": _IR_CACHE_MAX,
        "default_runtime_mode": "auto",
        "env": {
            "PYNE_COMPILE_DISK_CACHE": os.environ.get("PYNE_COMPILE_DISK_CACHE", "1"),
            "PYNE_COMPILE_CACHE_DIR": os.environ.get("PYNE_COMPILE_CACHE_DIR", "") or None,
            "PYNE_COMPILE_PREWARM": os.environ.get("PYNE_COMPILE_PREWARM", "1"),
        },
    }


def prewarm_enabled() -> bool:
    """Whether host/process prewarm is requested (``PYNE_COMPILE_PREWARM``, default on)."""
    return _env_truthy("PYNE_COMPILE_PREWARM", "1")


def _disk_cache_enabled() -> bool:
    """Opt-out disk module cache: ``PYNE_COMPILE_DISK_CACHE=0|false|no|off``."""
    return _env_truthy("PYNE_COMPILE_DISK_CACHE", "1")


def _disk_cache_dir() -> Path:
    """Resolve disk cache root (env override → XDG → ~/.cache).

    Deploy tip: set ``PYNE_COMPILE_CACHE_DIR=/data/compile-cache`` on a
    persistent volume so IR + Numba ``.nbc`` survive worker restarts.
    """
    env = os.environ.get("PYNE_COMPILE_CACHE_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "pynescript" / "compile"
    return Path.home() / ".cache" / "pynescript" / "compile"


def ensure_compile_cache_dir() -> Path | None:
    """Create the disk compile-cache directory when disk cache is enabled.

    Returns the resolved path, or ``None`` when disk cache is disabled or
    mkdir fails (soft — compile still works with memory-only caches).
    """
    if not _disk_cache_enabled():
        return None
    root = _disk_cache_dir()
    try:
        root.mkdir(parents=True, exist_ok=True)
        return root
    except OSError as exc:
        _log.debug("compile cache dir create failed (%s): %s", root, exc)
        return None


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _object_mode_rt_key(source: str) -> str:
    """Cache key for the transient realtime object-mode re-emit.

    Same derivation family as ``_COMPILE_CACHE`` (sha256 of the canonical input
    via :func:`_sha256_text`), with ``_DISK_META_VERSION`` mixed in so a
    deliberate generated-IR semantics bump also invalidates in-process entries
    (mirrors the disk index; a plain in-process code change cannot occur since
    the module is imported once). The transpile inputs on this path are fixed —
    ``force_object_mode=True`` and ``libraries=None`` — so ``source`` (already
    sanitized once by :func:`compile_script` before being stored on
    ``CompiledScript.source``) is the only variable input; if that ever changes,
    extend this key.
    """
    return _sha256_text(f"object-mode-rt|v{_DISK_META_VERSION}|{source}")


def _library_cache_key(source: str, libraries: list[dict[str, Any]]) -> str:
    """Cache key for the library-compile path (in-memory caches only).

    Design (mirrors :func:`_object_mode_rt_key`):

    * ``_DISK_META_VERSION`` is mixed in so a deliberate generated-IR semantics
      bump invalidates in-process entries, exactly like the disk index and the
      realtime re-emit key.
    * The script source and each library's ``source`` enter as sha256 digests
      inside one canonical JSON blob (``sort_keys``, tight separators, ASCII),
      so the key material is bounded regardless of library size.
    * Per library, only the fields the compiler reads are mixed in:
      ``namespace`` / ``name`` (coerced to ``str``), ``version`` (coerced with
      the same ``int(x or 1)`` rule the import matcher uses, falling back to
      ``str`` for non-numeric input), and the sha256 of ``source``. Extra keys
      present on the dict are ignored — they do not influence codegen.
    * **Declared order is significant.** Library identity is resolved by
      (namespace, name, version) with first match winning, so the position of
      an entry is part of the input contract for duplicate identities.
      Sorting would change which duplicate wins for permuted lists. The cost
      is a re-transpile (never a wrong hit) when callers permute the list;
      steady-state callers pass a stable order.

    Like the plain path, the returned key is computed on the sanitized source;
    :func:`compile_script` additionally probes a raw-source key before
    sanitizing so warm hits skip the sanitizer.

    The digest is a pure function of those canonical inputs, so identical
    inputs reuse a bounded memo (:func:`_library_cache_key_digest`) instead of
    re-hashing source text and rebuilding the JSON blob on every warm hit.
    The memo is keyed by value (coerced fields), not by object identity: fresh
    dicts with the same content hit, and in-place mutation of a library field
    misses. It is not a compile-result cache.
    """
    return _library_cache_key_digest(_DISK_META_VERSION, source, _library_rows(libraries))


def _non_dict_library_token(item: Any) -> str:
    """Stable, bounded token for a non-dict library entry.

    The compiler ignores non-dict entries, but the key derivation must still be
    deterministic. A raw ``repr`` can embed a memory address and can be huge;
    strip addresses and hash a bounded prefix instead.
    """
    try:
        text = repr(item)
    except Exception:
        text = type(item).__name__
    text = re.sub(r" at 0x[0-9a-fA-F]+", "", text)
    return _sha256_text(text[:4096])


def _library_rows(libraries: list[dict[str, Any]]) -> tuple[tuple[str, str, Any, str], ...]:
    """Coerce libraries to the exact fields the digest hashes, in declared order.

    Non-dict entries become ``("", "", 1, _non_dict_library_token(item))``.
    Strings are stored by reference; content equality, not ``id()``, decides a
    memo hit.
    """
    rows: list[tuple[str, str, Any, str]] = []
    for item in libraries:
        if not isinstance(item, dict):
            rows.append(("", "", 1, _non_dict_library_token(item)))
            continue
        ns = str(item.get("namespace") or "")
        name = str(item.get("name") or "")
        raw_version = item.get("version")
        version_in: Any = raw_version if raw_version else 1
        try:
            version: Any = int(version_in)
        except Exception:
            version = str(version_in)
        lib_source = str(item.get("source") or "")
        rows.append((ns, name, version, lib_source))
    return tuple(rows)


@lru_cache(maxsize=_LIBRARY_KEY_CACHE_MAX)
def _library_cache_key_digest(
    version: int,
    source: str,
    rows: tuple[tuple[str, str, Any, str], ...],
) -> str:
    """sha256 digest of canonical library-compile inputs. Memoized by value."""
    libs: list[dict[str, Any]] = [
        {"n": ns, "m": name, "v": ver, "s": _sha256_text(lib_source)} for ns, name, ver, lib_source in rows
    ]
    blob = json.dumps(
        {"v": version, "src": _sha256_text(source), "libs": libs},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return _sha256_text(blob)


def _run_common_numba_builtin_warm() -> None:
    """Touch hot shared kernels once (may load Numba disk cache)."""
    from pynescript.compiler import numba_builtins as nb

    a = np.arange(32, dtype=np.float64)
    h = a + 1.0
    l = a - 1.0
    st2 = np.full(2, np.nan)
    st3 = np.full(3, np.nan)
    st4 = np.full(4, np.nan)
    st6 = np.full(6, np.nan)
    st7 = np.full(7, np.nan)
    raw = np.full(32, np.nan)
    raw2 = np.full(32, np.nan)
    for i in range(32):
        nb.numba_sma_inc(a, 5, i, st2)
        nb.numba_ema_inc(a, 5, i, st2.copy())
        nb.numba_rma_inc(a, 5, i, st2.copy())
        nb.numba_rsi_inc(a, 5, i, st3.copy())
        nb.numba_stdev_inc(a, 5, i, st3.copy())
        nb.numba_sum_inc(a, 5, i, st2.copy())
        nb.numba_wma_inc(a, 5, i, st3.copy())
        nb.numba_highest_inc(a, 5, i, st2.copy())
        nb.numba_lowest_inc(a, 5, i, st2.copy())
        nb.numba_atr_inc(h, l, a, 5, i, st2.copy())
        nb.numba_bb_inc(a, 5, 2.0, i, st3.copy())
        nb.numba_macd_inc(a, 3, 5, 2, i, st6.copy())
        nb.numba_swma(a, i)
        nb.numba_dema_inc(a, 5, i, st3.copy(), raw)
        nb.numba_tema_inc(a, 5, i, st4.copy(), raw, raw2)
        nb.numba_hma_inc(a, 9, i, st7.copy(), raw)
        nb.numba_kama_inc(a, 5, 2, 30, i, st3.copy())
        nb.numba_stochrsi_inc(a, 5, 5, i, np.full(8, np.nan))
        nb.numba_cmf_inc(h, l, a, np.ones(32), 5, i, st3.copy())
        nb.numba_change(a, 1, i)
        nb.numba_nz(float(i), 0.0)
        nb.numba_crossover(a, l, i)
        nb.numba_crossunder(a, h, i)


def _warm_common_numba_builtins() -> None:
    """JIT-compile the hottest shared kernels once per process.

    Generated ``execute_script_compiled`` still JITs per IR, but first-touch
    cost of common ``*_inc`` kernels is paid only once when many distinct
    scripts share the same builtins.

    On corrupt Numba ``.nbi``/``.nbc`` (EOFError / UnpicklingError), purges
    known cache dirs and retries once so cold starts stay resilient.
    """
    global _BUILTINS_WARMED
    if _BUILTINS_WARMED or not _HAS_NUMBA:
        return
    _BUILTINS_WARMED = True
    _dbg("prewarm: warming shared Numba builtins (first touch, JIT)")
    _stats.count("prewarm.builtin_warm")
    t0 = time.perf_counter()
    try:
        _call_with_numba_cache_recovery(_run_common_numba_builtin_warm)
    except Exception as exc:
        # Warm-up is best-effort; real compile path surfaces real errors.
        # Do not leave _BUILTINS_WARMED False forever on transient failure —
        # avoid thrashing; next compile still warms via generated entry.
        _log.debug("numba builtin prewarm failed (best-effort): %s", exc, exc_info=True)
        _dbg("prewarm: builtin warm FAILED after %.1fms: %s", (time.perf_counter() - t0) * 1000.0, exc)
        _stats.count("prewarm.builtin_warm_errors")
    else:
        _dbg("prewarm: builtins warm in %.1fms", (time.perf_counter() - t0) * 1000.0)
        _stats.latency("prewarm.builtin_warm", time.perf_counter() - t0)


def prewarm_numba_builtins(*, force: bool = False) -> bool:
    """Public cold-start hook: JIT shared kernels before the first script.

    Soft-fails when Numba is missing (returns ``False``). Safe to call from
    Pro API startup, ``POST /compile/prewarm``, or ``pynescript prewarm``.

    Parameters
    ----------
    force:
        When true, re-run warm-up even if already completed this process.

    Returns
    -------
    bool
        ``True`` if Numba is available (warm-up attempted or already done),
        ``False`` if Numba is missing.
    """
    global _BUILTINS_WARMED
    if not _HAS_NUMBA:
        _dbg("prewarm_numba_builtins: skipped (numba unavailable)")
        _stats.count("prewarm.calls", dim="no_numba")
        return False
    if force:
        _BUILTINS_WARMED = False
    ensure_compile_cache_dir()
    _dbg("prewarm_numba_builtins: force=%s cache_dir=%s", force, _disk_cache_dir())
    _stats.count("prewarm.calls", dim="forced" if force else "auto")
    _warm_common_numba_builtins()
    return True


def prewarm_scripts(
    sources: list[str] | tuple[str, ...] | None = None,
    *,
    force_builtins: bool = False,
) -> dict[str, Any]:
    """Warm shared Numba builtins and optionally compile a list of Pine scripts.

    Used by operators and the Pro API prewarm endpoint to pay cold JIT cost
    before the first user request. Failures on individual scripts are recorded
    (correctness over speed — no silent empty result).

    Parameters
    ----------
    sources:
        Optional Pine source strings to :func:`compile_script` into the
        in-process + disk caches. ``None`` / empty → builtins only.
    force_builtins:
        Forwarded to :func:`prewarm_numba_builtins`.

    Returns
    -------
    dict
        ``has_numba``, ``builtins_warmed``, ``disk_cache_dir``,
        ``scripts_ok``, ``scripts_failed``, ``errors`` (list of short strings).
    """
    ensure_compile_cache_dir()
    t_prewarm0 = time.perf_counter()
    n_requested = len(sources) if sources else 0
    _dbg(
        "prewarm_scripts: start scripts=%d force_builtins=%s has_numba=%s disk_cache=%s",
        n_requested,
        force_builtins,
        _HAS_NUMBA,
        _disk_cache_enabled(),
    )
    _stats.count("prewarm.scripts_calls")
    parser_ok = prewarm_parser()
    numba_ok = prewarm_numba_builtins(force=force_builtins)
    ok = 0
    failed = 0
    errors: list[str] = []
    if sources:
        for i, src in enumerate(sources):
            if not isinstance(src, str) or not src.strip():
                failed += 1
                errors.append(f"scripts[{i}]: empty source")
                continue
            try:
                t_script0 = time.perf_counter()
                compile_script(src)
                ok += 1
                _dbg(
                    "prewarm_scripts: scripts[%d] compiled in %.1fms (%d chars)",
                    i,
                    (time.perf_counter() - t_script0) * 1000.0,
                    len(src),
                )
            except Exception as exc:  # surface per-script; continue
                failed += 1
                msg = f"scripts[{i}]: {type(exc).__name__}: {exc}"
                if len(msg) > 240:
                    msg = msg[:237] + "..."
                errors.append(msg)
                _log.debug("prewarm_scripts failed for scripts[%s]: %s", i, exc, exc_info=True)
                _dbg("prewarm_scripts: scripts[%d] FAILED: %s", i, exc)
    _prewarm_ms = (time.perf_counter() - t_prewarm0) * 1000.0
    _dbg(
        "prewarm_scripts: done in %.1fms ok=%d failed=%d builtins_warmed=%s",
        _prewarm_ms,
        ok,
        failed,
        _BUILTINS_WARMED,
    )
    _stats.count("prewarm.scripts_ok", ok)
    _stats.count("prewarm.scripts_failed", failed)
    _stats.latency("prewarm.total", _prewarm_ms / 1000.0)
    stats = compile_cache_stats()
    return {
        "has_numba": numba_ok,
        "parser_warmed": parser_ok,
        "builtins_warmed": bool(stats.get("builtins_warmed")),
        "disk_cache_enabled": bool(stats.get("disk_cache_enabled")),
        "disk_cache_dir": stats.get("disk_cache_dir"),
        "source_entries": stats.get("source_entries"),
        "ir_entries": stats.get("ir_entries"),
        "scripts_ok": ok,
        "scripts_failed": failed,
        "errors": errors,
    }


def transpile(source: str) -> str:
    """Parse Pine source and return generated Python/Numba source string.

    Does **not** sanitize, exec, JIT, or cache. Useful for debugging the emitter.
    Empty visitor output raises :class:`CompileEmitError`.
    """
    tree = parse(source, mode="exec")
    visitor = CompilerVisitor()
    code = visitor.visit(tree)
    if not isinstance(code, str) or not code.strip():
        msg = "CompilerVisitor produced empty code"
        raise CompileEmitError(msg)
    return code


def _as_f64(x: np.ndarray | list[float]) -> np.ndarray:
    """Convert to contiguous float64 without copying when already correct."""
    if isinstance(x, np.ndarray) and x.dtype == np.float64 and x.flags.c_contiguous:
        return x
    return np.asarray(x, dtype=np.float64)


@dataclass
class CompiledScript:
    """A compiled Pine script ready to run over OHLCV arrays.

    Attributes
    ----------
    source:
        Original Pine source (post-sanitize when produced by :func:`compile_script`).
    generated_code:
        Full Python module text (imports + UDFs + ``execute_script_compiled``).
    execute:
        Bound ``execute_script_compiled(open, high, low, close, volume)`` callable.
        Numeric mode is an ``@numba.njit`` function; object mode is plain Python.
    plot_titles:
        Ordered titles used to map numeric-mode tuple returns onto dict keys.
    plot_kinds:
        Per-plot kind tags (``plot`` / ``hline`` / ``fill``) aligned with
        :attr:`plot_titles`.
    plot_attrs:
        Constant-folded AXIS plot attrs per plot (linewidth / offset /
        style / …) aligned with :attr:`plot_titles`; empty dicts for
        plots without literal attrs.
    object_mode:
        ``True`` when the emit path (or nopython fallback) used the pure-Python
        bar loop. Controls packing only indirectly — the callable already matches.
    nopython_fallback_reason:
        When numeric warm-up **or** the first real ``run`` failed with a Numba
        typing/nopython error and the engine re-emitted object mode, a short
        human-readable cause. ``None`` when numeric mode succeeded or object
        mode was selected by the visitor.
    """

    source: str
    generated_code: str
    execute: Callable[..., Any]
    plot_titles: list[str] = field(default_factory=list)
    plot_kinds: list[str] = field(default_factory=list)
    plot_attrs: list[dict[str, Any]] = field(default_factory=list)
    object_mode: bool = False
    nopython_fallback_reason: str | None = None
    # Host-supplied per-bar columns this script reads, sorted. ``run`` maps each
    # to a positional array after ``time_arr`` (NaN when the host omits it).
    host_column_names: tuple[str, ...] = ()
    # Realtime ticks reuse the same source; hash the cache key once per script.
    _object_mode_rt_key_cache: str | None = field(default=None, init=False, repr=False, compare=False)

    def run(
        self,
        open_: np.ndarray | list[float],
        high: np.ndarray | list[float],
        low: np.ndarray | list[float],
        close: np.ndarray | list[float],
        volume: np.ndarray | list[float] | None = None,
        time: np.ndarray | list[float] | None = None,
        *,
        rt_first: int | None = None,
        rt_ticks: int = 1,
        data_feed: Any = None,
        feed_symbol: str = "",
        data_provider: Any = None,
        extra_columns: dict[str, np.ndarray] | None = None,
    ) -> dict[str, Any]:
        """Execute over full series; returns plots (+ optional ``__drawings`` / strategy).

        Coerces inputs to float64, defaults volume to ones, validates equal lengths,
        then :meth:`_pack_result` on the raw ``execute`` return value.

        *time* is bar-open Unix ms. When omitted, synthetic ``bar_index * 60_000``
        is used (unit-test / pure-compile default). Runtime hosts should pass
        real OHLCV timestamps for calendar/``timestamp``/``time[n]`` parity.

        *rt_first* / *rt_ticks* are realtime window kwargs (defaults keep the
        historical 6-arg execute). Object mode uses them directly. Numeric mode
        routes an active window (``rt_first is not None``) through a transient
        object-mode script; historical numeric runs (no ``rt_first``) ignore
        them. *data_feed* / *feed_symbol* drive last-bar
        ``poll_forming_ohlcv`` on object-mode ticks. *data_provider* (and
        *data_feed* OHLCV) feed object-mode HTF ``request.security`` merge.

        *extra_columns* maps a host-column name (``aggressor_side`` / ``bid`` /
        ``ask``) to a per-bar float64 series. Only names in
        :attr:`host_column_names` are consumed; an omitted name becomes all-NaN
        and an extra key the script never reads is ignored. A supplied series
        whose length differs from OHLCV raises ``ValueError``.
        """
        o = _as_f64(open_)
        h = _as_f64(high)
        l = _as_f64(low)
        c = _as_f64(close)
        if volume is None:
            v = np.ones(len(c), dtype=np.float64)
        else:
            v = _as_f64(volume)
        n = len(c)
        if not (len(o) == len(h) == len(l) == n == len(v)):
            msg = "OHLCV arrays must have the same length"
            raise ValueError(msg)
        if time is None:
            t = np.arange(n, dtype=np.float64) * 60000.0
        else:
            t = _as_f64(time)
            if len(t) != n:
                msg = "time array must have the same length as OHLCV"
                raise ValueError(msg)
        host_args = self._coerce_host_columns(n, extra_columns)
        if rt_first is not None and not self.object_mode:
            # Numeric emit hardcodes historical barstate flags and has no tick
            # loop. Do not silently ignore an active realtime window: run this
            # call through a recovered object-mode script (same contract the
            # Runtime host applies) and leave ``self`` numeric for later
            # historical runs.
            recovered = self._object_mode_for_realtime()
            return recovered.run(
                o,
                h,
                l,
                c,
                v,
                time=t,
                rt_first=rt_first,
                rt_ticks=rt_ticks,
                data_feed=data_feed,
                feed_symbol=feed_symbol,
                data_provider=data_provider,
                extra_columns=extra_columns,
            )
        rt_kw: dict[str, Any] = {}
        if self.object_mode:
            rt_kw["rt_first"] = rt_first
            rt_kw["rt_ticks"] = rt_ticks
            if data_feed is not None:
                rt_kw["data_feed"] = data_feed
                rt_kw["feed_symbol"] = feed_symbol or ""
            if data_provider is not None:
                rt_kw["data_provider"] = data_provider
        # Recover from truncated Numba .nbi/.nbc left after code edits / crashes.
        try:
            raw = _call_execute_with_recovery(self.execute, o, h, l, c, v, t, host_args=host_args, **rt_kw)
        except Exception as exc:
            # Dummy-OHLCV warm-up can miss nopython typing that only blows up
            # on real bars / object values. Do not leak TypingError to the host.
            if self.object_mode or not _is_numba_nopython_failure(exc):
                raise
            raw = self._recover_nopython_at_run(
                exc,
                o,
                h,
                l,
                c,
                v,
                t,
                host_args=host_args,
                rt_first=rt_first,
                rt_ticks=rt_ticks,
                data_feed=data_feed,
                feed_symbol=feed_symbol,
                data_provider=data_provider,
            )
        return self._pack_result(raw)

    def _coerce_host_columns(
        self,
        n: int,
        extra_columns: dict[str, np.ndarray] | None,
    ) -> tuple[np.ndarray, ...]:
        """Positional host-column arrays for ``execute``, one per declared name.

        Missing names become all-NaN; supplied names are coerced to float64 and
        length-checked. Keys the script never reads are ignored.
        """
        if not self.host_column_names:
            return ()
        out: list[np.ndarray] = []
        for name in self.host_column_names:
            supplied = extra_columns.get(name) if extra_columns else None
            if supplied is None:
                out.append(np.full(n, np.nan, dtype=np.float64))
                continue
            arr = np.asarray(supplied, dtype=np.float64)
            if arr.shape[0] != n:
                msg = f"extra column {name!r} has length {arr.shape[0]}, expected {n}"
                raise ValueError(msg)
            out.append(arr)
        return tuple(out)

    def _object_mode_for_realtime(self) -> CompiledScript:
        """Re-emit this source as object mode for one realtime run.

        Numeric nopython has no tick loop; object mode owns ``var``/``varip``
        rollback and ``barstate`` flags. The recovered instance is transient so
        the numeric cache entry stays numeric for historical runs.

        The re-emit is a pure function of the source, so identical inputs reuse
        a small process-wide LRU (``_OBJECT_MODE_RT_CACHE``, bounded by
        ``_IR_CACHE_MAX``) instead of re-transpiling on every realtime tick.
        The cached instance is shared across ticks; per-run mutable state
        (module-level ``__alerts`` / ``__alert_fire_bars`` and the like) is
        re-initialized inside ``execute_script_compiled`` on every call, so
        reusing the cached instance does not leak state between runs.
        """
        key = self._object_mode_rt_key_cache
        if key is None:
            key = _object_mode_rt_key(self.source)
            self._object_mode_rt_key_cache = key
        cached = _cache_get(_OBJECT_MODE_RT_CACHE, key)
        if cached is not None:
            _dbg("object_mode_for_realtime: cache hit key=%s", key[:12])
            return cached
        code, titles, kinds, _, attrs = _transpile_once(self.source, force_object_mode=True)
        compiled = _exec_generated(
            self.source,
            code,
            titles,
            True,
            plot_kinds=kinds,
            plot_attrs=attrs,
        )
        _cache_put(_OBJECT_MODE_RT_CACHE, key, compiled, _IR_CACHE_MAX)
        return compiled

    def _recover_nopython_at_run(
        self,
        exc: BaseException,
        o: np.ndarray,
        h: np.ndarray,
        l: np.ndarray,
        c: np.ndarray,
        v: np.ndarray,
        t: np.ndarray,
        *,
        host_args: tuple[np.ndarray, ...] = (),
        rt_first: int | None = None,
        rt_ticks: int = 1,
        data_feed: Any = None,
        feed_symbol: str = "",
        data_provider: Any = None,
    ) -> Any:
        """Re-emit object mode after a run-time nopython failure and retry once.

        Mutates this instance in place (execute / object_mode / generated_code /
        nopython_fallback_reason) so the in-process compile cache stays recovered.
        Best-effort: if re-emit or the object-mode retry fails, that error is
        raised (original nopython error is ``__cause__`` on re-emit failure).
        """
        reason = _format_fallback_reason(exc)
        _log.info("run nopython → object mode: %s", reason)
        try:
            code_o, titles_o, kinds_o, _, attrs_o = _transpile_once(self.source, force_object_mode=True)
            recovered = _exec_generated(
                self.source,
                code_o,
                titles_o,
                True,
                ir_key=_sha256_text(code_o),
                nopython_fallback_reason=reason,
                plot_kinds=kinds_o,
                plot_attrs=attrs_o,
            )
        except Exception as rec_exc:
            raise rec_exc from exc
        self.execute = recovered.execute
        self.generated_code = recovered.generated_code
        self.object_mode = True
        self.nopython_fallback_reason = recovered.nopython_fallback_reason or reason
        self.plot_titles = list(recovered.plot_titles)
        self.plot_kinds = list(recovered.plot_kinds)
        self.plot_attrs = [dict(a) for a in recovered.plot_attrs]
        self.host_column_names = tuple(recovered.host_column_names)
        rec_kw: dict[str, Any] = {"rt_first": rt_first, "rt_ticks": rt_ticks}
        if data_feed is not None:
            rec_kw["data_feed"] = data_feed
            rec_kw["feed_symbol"] = feed_symbol or ""
        if data_provider is not None:
            rec_kw["data_provider"] = data_provider
        return _call_execute_with_recovery(self.execute, o, h, l, c, v, t, host_args=host_args, **rec_kw)

    def _pack_result(self, raw: Any) -> dict[str, Any]:
        """Map execute() output to the public plot-title dict.

        Numeric mode returns a tuple (or list) of plot arrays (avoids Numba
        typed.Dict). Object mode still returns a mapping (drawings / strategy
        extras).

        Series keys are **uniquified** like interpret Runtime packaging
        (``title``, ``title_2``, …) so duplicate ``plot(..., title=)`` strings
        do not silently drop earlier series (structural_only / false MISMATCH).
        """
        if _is_plot_sequence(raw):
            packed = _pack_plot_sequence(raw, self.plot_titles)
            if not self.object_mode:
                _apply_bgcolor_series(packed, self.plot_titles, self.plot_kinds, self.plot_attrs)
                _apply_plotshape_series(packed, self.plot_titles, self.plot_kinds)
                drawings = _synthesize_hline_fill_drawings(packed, self.plot_titles, self.plot_kinds, self.plot_attrs)
                if drawings:
                    packed["__drawings"] = drawings
            return packed
        packed = _normalize_result(raw)
        if "__drawings" in packed:
            # A numeric-synthesized bgcolor/plotshape also has a plot array. In
            # a mixed script that flipped to object mode, the drawing event is
            # the series source; drop the duplicate plot key so the host does
            # not uniquify it to ``title_2``.
            drawings = packed["__drawings"]
            for i, kind in enumerate(self.plot_kinds):
                if kind not in ("bgcolor", "plotshape"):
                    continue
                title = self.plot_titles[i] if i < len(self.plot_titles) else f"plot_{i}"
                if any(isinstance(d, dict) and d.get("kind") == kind and d.get("title") == title for d in drawings):
                    packed.pop(title, None)
        if not self.object_mode and "__drawings" not in packed:
            drawings = _synthesize_hline_fill_drawings(packed, self.plot_titles, self.plot_kinds, self.plot_attrs)
            if drawings:
                packed["__drawings"] = drawings
        return packed


def _call_execute_with_recovery(
    execute: Callable[..., Any],
    o: np.ndarray,
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    v: np.ndarray,
    t: np.ndarray,
    *,
    host_args: tuple[np.ndarray, ...] = (),
    **kwargs: Any,
) -> Any:
    """Call ``execute_script_compiled`` with Numba cache + legacy arity recovery.

    Current IR is ``(open, high, low, close, volume, time)`` plus optional
    host-column arrays (positional, after ``time``) and object-mode
    ``rt_first`` / ``rt_ticks`` / ``data_feed`` / ``feed_symbol`` /
    ``data_provider`` kwargs. Disk modules from older engines may still be
    6-arg (no realtime kwargs) or 5-arg (no ``time_arr``).
    On that TypeError, retry without kwargs then without *t* so stale disk IR
    still runs instead of hard-failing the host. A host-column call never
    falls back to dropping its arrays: an arity mismatch there is a real error.
    """
    try:
        if kwargs:
            return _call_with_numba_cache_recovery(execute, o, h, l, c, v, t, *host_args, **kwargs)
        return _call_with_numba_cache_recovery(execute, o, h, l, c, v, t, *host_args)
    except TypeError as exc:
        if host_args:
            # Do not silently drop host columns to satisfy stale IR.
            raise
        if kwargs:
            try:
                return _call_execute_with_recovery(execute, o, h, l, c, v, t)
            except TypeError:
                raise exc from None
        if not _is_legacy_execute_arity_error(exc):
            raise
        _log.debug(
            "execute arity mismatch (legacy 5-arg IR?); retrying without time_arr: %s",
            exc,
        )
        try:
            return _call_with_numba_cache_recovery(execute, o, h, l, c, v)
        except TypeError:
            raise exc from None


def _is_legacy_execute_arity_error(exc: BaseException) -> bool:
    """True when *exc* looks like 5-arg vs 6-arg ``execute_script_compiled``."""
    if not isinstance(exc, TypeError):
        return False
    msg = str(exc)
    # CPython: "takes 5 positional arguments but 6 were given"
    # Numba dispatcher wrappers may phrase differently.
    if "positional argument" in msg and ("5" in msg or "6" in msg):
        return True
    if "takes 5" in msg and "6" in msg:
        return True
    if "expected 5" in msg and "6" in msg:
        return True
    return False


def _is_plot_sequence(raw: Any) -> bool:
    """True when *raw* is a tuple/list of per-plot series (numeric emit shape).

    Distinguishes plot tuples from a bare list that is itself one series, and
    from mappings. Empty tuple/list counts as a (no-plot) sequence.
    """
    if isinstance(raw, tuple):
        return True
    if not isinstance(raw, list):
        return False
    if not raw:
        return True
    # List of arrays / array-likes from numeric emit (never a single series of
    # scalars — those come as ndarray or go through mapping normalize).
    first = raw[0]
    if isinstance(first, np.ndarray):
        return True
    # Nested sequence of equal-length samples is ambiguous; only treat as multi
    # plot when elements look like full series (list/tuple), not scalars.
    if isinstance(first, (list, tuple)):
        return True
    return False


def _uniquify_series_key(base: str, used: set[str]) -> str:
    """Return *base* or ``base_2`` / ``base_3`` … not already in *used*.

    Matches interpret Runtime packaging (``backend.runtime`` series_map loop).
    """
    key = base
    if key not in used:
        used.add(key)
        return key
    suffix = 2
    while True:
        candidate = f"{base}_{suffix}"
        if candidate not in used:
            used.add(candidate)
            return candidate
        suffix += 1


def _synthesize_hline_fill_drawings(
    packed: dict[str, Any],
    titles: list[str],
    kinds: list[str],
    attrs: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Per-bar hline/fill events for nopython scripts (no in-loop ``__drawings``).

    ``attrs`` is the compiler's constant-folded plot-attrs list (aligned with
    *titles*). hline color/linestyle/linewidth are copied onto every synthesized
    event so the host's normal ``__drawings`` → ``plot_meta`` backfill sees the
    same visual metadata object mode carries.
    """
    n = 0
    for v in packed.values():
        if isinstance(v, np.ndarray) and v.ndim == 1:
            n = int(v.shape[0])
            break
    if n <= 0 or not kinds:
        return []
    attr_list = list(attrs or [])
    drawings: list[dict[str, Any]] = []
    for i, kind in enumerate(kinds):
        if kind not in ("hline", "fill"):
            continue
        title = titles[i] if i < len(titles) else f"plot_{i}"
        series = packed.get(title)
        ev_attrs = attr_list[i] if i < len(attr_list) else {}
        for bar in range(n):
            ev: dict[str, Any] = {"kind": kind, "bar": bar, "title": title}
            if kind == "hline":
                for key in ("color", "linestyle", "linewidth"):
                    if ev_attrs.get(key) is not None:
                        ev[key] = ev_attrs[key]
                if isinstance(series, np.ndarray) and bar < len(series):
                    val = series[bar]
                    ev["price"] = float(val) if val == val else None
            drawings.append(ev)
    return drawings


def _apply_bgcolor_series(
    packed: dict[str, Any],
    titles: list[str],
    kinds: list[str],
    attrs: list[dict[str, Any]] | None = None,
) -> None:
    """Map numeric bgcolor 0/1 code arrays to interpret-style color/None cells.

    The numeric path cannot store color strings in a Numba array; the compiler
    records the constant true/false colors in plot_attrs and writes a 0/1 code
    series. This host-side pass restores the color strings (or None) so the
    series key/value contract matches interpret.
    """
    attr_list = list(attrs or [])
    for i, kind in enumerate(kinds):
        if kind != "bgcolor":
            continue
        title = titles[i] if i < len(titles) else f"plot_{i}"
        series = packed.get(title)
        if not isinstance(series, np.ndarray):
            continue
        ev_attrs = attr_list[i] if i < len(attr_list) else {}
        true_color = ev_attrs.get("true_color")
        false_color = ev_attrs.get("false_color")
        out = np.empty(series.shape, dtype=object)
        # Non-zero, finite cells -> true_color; everything else -> false_color.
        # Vectorized: avoids a per-element Python loop over every bar.
        try:
            arr = np.asarray(series, dtype=np.float64)
            fired = ~np.isnan(arr) & (arr != 0.0)
        except (TypeError, ValueError):
            fired = np.zeros(series.shape, dtype=bool)
        out[fired] = true_color
        out[~fired] = false_color
        packed[title] = out


def _apply_plotshape_series(
    packed: dict[str, Any],
    titles: list[str],
    kinds: list[str],
) -> None:
    """Map numeric plotshape 1/0 marker arrays to interpret-style True/None cells.

    The numeric path stores a float64 marker series (1.0 where the condition
    fired, 0.0 otherwise). Interpret exports a bool/None series: ``True`` on a
    fired bar and ``None`` when no marker is drawn. This host-side pass
    restores that contract; plot_meta style/location/text/size are stamped
    separately from the compiler's folded plot_attrs.
    """
    for i, kind in enumerate(kinds):
        if kind != "plotshape":
            continue
        title = titles[i] if i < len(titles) else f"plot_{i}"
        series = packed.get(title)
        if not isinstance(series, np.ndarray):
            continue
        out = np.empty(series.shape, dtype=object)
        # 1.0 (fired) -> True, 0.0/NaN -> None. Vectorized over every bar.
        try:
            arr = np.asarray(series, dtype=np.float64)
            fired = ~np.isnan(arr) & (arr != 0.0)
        except (TypeError, ValueError):
            fired = np.zeros(series.shape, dtype=bool)
        out[fired] = True
        out[~fired] = None
        packed[title] = out


def _pack_plot_sequence(
    raw: tuple[Any, ...] | list[Any],
    plot_titles: list[str] | None,
) -> dict[str, Any]:
    """Map a numeric-mode plot tuple/list onto uniquified title keys.

    Extra series beyond ``plot_titles`` get ``plot_{i}`` keys (never dropped).
    Missing series for trailing titles are omitted (partial return).
    """
    titles = list(plot_titles or [])
    out: dict[str, Any] = {}
    used: set[str] = set()
    n = len(raw)
    for i in range(n):
        if i < len(titles):
            base = titles[i]
            if base is None or (isinstance(base, str) and not str(base).strip()):
                base = f"plot_{i}"
            else:
                base = str(base)
        else:
            base = f"plot_{i}"
        key = _uniquify_series_key(base, used)
        out[key] = _coerce_plot_array(raw[i])
    return out


def _coerce_plot_array(v: Any) -> Any:
    """Ensure plot series are float64 arrays without redundant copies.

    ``None`` cells in Python lists become ``nan`` (interpret ``None`` parity for
    hosts that later JSON-null non-finites). Object arrays that cannot cast stay
    as-is (color/string columns) — never silent-coerce to zeros.
    """
    if v is None:
        # Single missing series → empty (caller should not pass None for a column)
        return np.asarray([], dtype=np.float64)
    if isinstance(v, np.ndarray):
        if v.dtype == np.float64:
            return v
        # Prefer float64 for numeric/object-with-None; keep non-castable dtypes.
        if v.dtype.kind in "biufc" or v.dtype == object:
            try:
                return v.astype(np.float64, copy=False)
            except (TypeError, ValueError):
                return v
        return v
    if isinstance(v, (list, tuple)):
        # Explicit path: None → nan without going through object→float pitfalls
        # on heterogeneous rows.
        try:
            out = np.empty(len(v), dtype=np.float64)
            for i, x in enumerate(v):
                if x is None:
                    out[i] = np.nan
                else:
                    try:
                        fx = float(x)
                        out[i] = fx
                    except (TypeError, ValueError):
                        # Fall back to asarray for exotic cells
                        return np.asarray(v, dtype=np.float64)
            return out
        except (TypeError, ValueError):
            pass
    try:
        return np.asarray(v, dtype=np.float64)
    except (TypeError, ValueError):
        return v


def _normalize_result(raw: Any) -> dict[str, Any]:
    """Convert numba typed dict / mapping / None into plain dict.

    Plot series become ``float64`` arrays. ``__drawings`` / ``__events``
    (object-mode) pass through as Python lists. Strategy scalars under ``__*``
    stay scalars; array-valued ``__*`` (e.g. equity series) are coerced.

    Bare sequences without :class:`CompiledScript` titles use ``plot_0``…
    (legacy / direct call). Does **not** invent zeros for missing plots.
    """
    if raw is None:
        return {}
    if _is_plot_sequence(raw):
        # Bare sequence without titles context — index keys
        return _pack_plot_sequence(raw, None)
    try:
        items = raw.items()
    except Exception:
        # Scalar / single array return — wrap under default key
        return {"plot": _coerce_plot_array(raw)}
    out: dict[str, Any] = {}
    used: set[str] = set()
    for k, v in items:
        key = str(k) if k is not None else ""
        if not str(key).strip():
            # Match interpret empty-title packaging: plot_N, not "plot".
            n = sum(1 for existing in out if not str(existing).startswith("__"))
            key = f"plot_{n}"
        if key in ("__drawings", "__events", "__alerts"):
            # Event containers stay Python lists. Coercing them to a float
            # array (an *empty* list becomes an empty float64 array) loses the
            # payload and makes truthiness checks raise.
            out[key] = list(v) if v is not None else []
            continue
        if key.startswith("__") and not isinstance(v, (list, tuple, np.ndarray)):
            # strategy scalars: __equity, __netprofit, __position_size
            out[key] = v
            continue
        # Guard against pathological duplicate keys from exotic mappings
        if key in out and not key.startswith("__"):
            key = _uniquify_series_key(key, used)
        else:
            used.add(key)
        out[key] = _coerce_plot_array(v)
    return out


def _is_numba_nopython_failure(exc: BaseException) -> bool:
    """True when *exc* looks like a Numba nopython / typing failure.

    Used to re-emit object mode when pure-numeric njit cannot accept the
    generated code (pyobject arrays, unicode ``isnan``, missing impls, …).
    """
    name = type(exc).__name__
    if name in ("TypingError", "NumbaError", "NumbaTypeError", "LoweringError"):
        return True
    # Importable numba exception types (when installed)
    if _HAS_NUMBA:
        try:
            from numba.core.errors import NumbaError as _NumbaError
            from numba.core.errors import TypingError as _TypingError

            if isinstance(exc, (_TypingError, _NumbaError)):
                return True
        except Exception:
            pass
    msg = str(exc)
    markers = (
        "Failed in nopython mode",
        "non-precise type array(pyobject",
        "No implementation of function",
        "cannot determine Numba type",
        "TypingError",
        "isnan(unicode_type)",
        "unicode_type",
        "array(pyobject",
        "Unknown attribute",
        "Invalid use of",
    )
    return any(m in msg for m in markers)


def _format_fallback_reason(exc: BaseException) -> str:
    """Short, user-facing reason for nopython → object-mode recovery."""
    name = type(exc).__name__
    msg = str(exc).strip().replace("\n", " ")
    if len(msg) > 240:
        msg = msg[:237] + "..."
    if msg:
        return f"nopython JIT failed ({name}): {msg}"
    return f"nopython JIT failed ({name})"


def _transpile_once(
    source: str,
    *,
    force_object_mode: bool = False,
    libraries: list[dict[str, Any]] | None = None,
) -> tuple[str, list[str], list[str], bool, list[dict[str, Any]]]:
    """Parse + emit.

    Returns ``(generated_code, plot_titles, plot_kinds, object_mode,
    plot_attrs)`` where *plot_attrs* holds constant-folded AXIS attrs per
    plot (empty dicts when the call had none).
    """
    try:
        tree = parse(source, mode="exec")
    except Exception as exc:
        # Surface parse failures as CompileError so auto-mode reasons stay typed.
        raise CompileEmitError(f"parse failed: {exc}") from exc
    visitor = CompilerVisitor(force_object_mode=force_object_mode, libraries=libraries)
    code = visitor.visit(tree)
    if visitor.library_inline_error:
        raise CompileEmitError(visitor.library_inline_error)
    if not isinstance(code, str) or not code.strip():
        msg = "CompilerVisitor produced empty code"
        raise CompileEmitError(msg)
    object_mode = bool(visitor.object_mode) or force_object_mode
    # Collect titles then uniquify so CompiledScript.plot_titles matches run()
    # keys (interpret-style ``title_2``). Numeric packing uses this list; object
    # emit still embeds visitor titles in the dict literal (Agent 03 handoff
    # if plot() does not call _unique_plot_title).
    raw_titles: list[str] = []
    for i, p in enumerate(visitor.plots):
        t = p.get("title", f"plot_{i}")
        if t is None or (isinstance(t, str) and not str(t).strip()):
            t = f"plot_{i}"
        else:
            t = str(t)
        raw_titles.append(t)
    titles = _uniquify_title_list(raw_titles)
    kinds = [str(p.get("kind") or "plot") for p in visitor.plots]
    if len(kinds) < len(titles):
        kinds.extend("plot" for _ in range(len(titles) - len(kinds)))
    attrs = [dict(p.get("attrs") or {}) for p in visitor.plots]
    if len(attrs) < len(titles):
        attrs.extend({} for _ in range(len(titles) - len(attrs)))
    del attrs[len(titles) :]
    return code, titles, kinds, object_mode, attrs


def _uniquify_title_list(titles: list[str]) -> list[str]:
    """Stable uniquify of plot title list (``a``, ``a_2``, …)."""
    used: set[str] = set()
    out: list[str] = []
    for i, t in enumerate(titles):
        base = t if t else f"plot_{i}"
        out.append(_uniquify_series_key(str(base), used))
    return out


def _code_for_disk(code: str, *, object_mode: bool) -> str:
    """Rewrite njit decorator so Numba can cache machine code from a real file."""
    if object_mode or _NJIT_CACHE_FALSE not in code:
        return code
    return code.replace(_NJIT_CACHE_FALSE, _NJIT_CACHE_TRUE)


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _disk_ir_path(ir_key: str) -> Path:
    return _disk_cache_dir() / f"ir_{ir_key[:40]}.py"


def _disk_src_meta_path(source_key: str) -> Path:
    return _disk_cache_dir() / f"src_{source_key[:40]}.json"


def _disk_write_artifacts(
    *,
    source_key: str,
    ir_key: str,
    code: str,
    titles: list[str],
    object_mode: bool,
    nopython_fallback_reason: str | None,
    kinds: list[str] | None = None,
    attrs: list[dict[str, Any]] | None = None,
) -> None:
    if not _disk_cache_enabled():
        return
    try:
        disk_code = _code_for_disk(code, object_mode=object_mode)
        _write_text_atomic(_disk_ir_path(ir_key), disk_code)
        meta = {
            "v": _DISK_META_VERSION,
            "ir_key": ir_key,
            "titles": list(titles),
            "kinds": list(kinds or []),
            "attrs": [dict(a or {}) for a in (attrs or [])],
            "object_mode": bool(object_mode),
            "nopython_fallback_reason": nopython_fallback_reason,
        }
        _write_text_atomic(_disk_src_meta_path(source_key), json.dumps(meta, separators=(",", ":")))
    except OSError as exc:
        _log.debug("disk compile cache write failed: %s", exc)


# Curated ``__builtins__`` allowlist shared by every generated-module exec path.
#
# The disk-module loader (:func:`_import_disk_module` via importlib) and the
# in-memory loader (:func:`_exec_generated` via ``exec``) run the *same*
# compiler-derived module text. They must use the same allowlist so the sandbox
# depth does not depend on whether the disk cache is warm.
#
# Deliberately absent: ``open``, ``exec``, ``eval``, ``compile``, ``globals``,
# ``locals``, ``vars``, ``breakpoint``, ``input``, ``os``, ``subprocess``.
# ``__import__`` is required by the fixed ``import`` statements the emitter
# writes (all literal constants; no Pine-controlled string reaches an import
# argument). Exception classes are emitted ``except`` targets and grant no
# capability. See ``docs/security/restricted_exec_builtins_audit_2026-12-10.md``.
_RESTRICTED_BUILTINS: dict[str, Any] = {
    "__import__": __import__,  # required by the `import` statement
    "abs": abs,
    "all": all,
    "any": any,
    "ascii": ascii,
    "bin": bin,
    "bool": bool,
    "bytearray": bytearray,
    "bytes": bytes,
    "callable": callable,
    "chr": chr,
    "classmethod": classmethod,
    "complex": complex,
    "dict": dict,
    "divmod": divmod,
    "enumerate": enumerate,
    # Exception classes named by emitted ``except`` clauses. They are inert:
    # catching one grants no filesystem/network/process capability. Without them
    # the generated handler itself raises ``NameError`` on a restricted path.
    "Exception": Exception,
    "filter": filter,
    "float": float,
    "frozenset": frozenset,
    "getattr": getattr,
    "hasattr": hasattr,
    "hash": hash,
    "hex": hex,
    "id": id,
    "int": int,
    "isinstance": isinstance,
    "issubclass": issubclass,
    "iter": iter,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "memoryview": memoryview,
    "min": min,
    "next": next,
    "object": object,
    "oct": oct,
    "ord": ord,
    "pow": pow,
    "print": print,
    "range": range,
    "repr": repr,
    "reversed": reversed,
    "round": round,
    "set": set,
    "setattr": setattr,
    "slice": slice,
    "sorted": sorted,
    "staticmethod": staticmethod,
    "str": str,
    "sum": sum,
    "super": super,
    "tuple": tuple,
    "type": type,
    "TypeError": TypeError,
    "ValueError": ValueError,
    "zip": zip,
}


def _restricted_builtins() -> dict[str, Any]:
    """Return a fresh copy of the curated ``__builtins__`` allowlist.

    A copy per module keeps one module from mutating the shared allowlist seen by
    another; the keys/values are the same single source of truth.
    """
    return dict(_RESTRICTED_BUILTINS)


def _import_disk_module(ir_key: str, code: str, *, object_mode: bool) -> Callable[..., Any] | None:
    """Load ``execute_script_compiled`` from a disk module (enables Numba file cache)."""
    if not _disk_cache_enabled():
        return None
    try:
        path = _disk_ir_path(ir_key)
        disk_code = _code_for_disk(code, object_mode=object_mode)
        if not path.is_file() or path.read_text(encoding="utf-8") != disk_code:
            _write_text_atomic(path, disk_code)
        mod_name = f"pynescript_compiled_{ir_key[:24]}"
        # Drop stale module so re-compile after IR change reloads.
        if mod_name in sys.modules:
            del sys.modules[mod_name]
        spec = importlib.util.spec_from_file_location(mod_name, path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        # Importlib injects the full builtins into module globals unless one is
        # already present. Pin the curated allowlist *before* ``exec_module`` so
        # this path has the same sandbox depth as the in-memory exec path.
        module.__dict__["__builtins__"] = _restricted_builtins()
        sys.modules[mod_name] = module
        spec.loader.exec_module(module)
        fn = getattr(module, "execute_script_compiled", None)
        if fn is None or not callable(fn):
            return None
        return fn
    except Exception as exc:
        _log.debug("disk module import failed for %s: %s", ir_key[:12], exc, exc_info=True)
        return None


def _read_disk_src_meta(source_key: str) -> dict[str, Any] | None:
    """Load source→IR disk index JSON, or None if missing/invalid."""
    if not _disk_cache_enabled():
        return None
    meta_path = _disk_src_meta_path(source_key)
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if int(meta.get("v", 0)) != _DISK_META_VERSION:
            return None
        if not meta.get("ir_key"):
            return None
        return meta
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        _log.debug("disk src meta read failed: %s", exc)
        return None


def _try_load_disk_compiled(source: str, source_key: str) -> CompiledScript | None:
    """Rehydrate CompiledScript from disk source index + IR module (no re-parse)."""
    meta = _read_disk_src_meta(source_key)
    if meta is None:
        return None
    try:
        ir_key = str(meta["ir_key"])
        titles = list(meta.get("titles") or [])
        object_mode = bool(meta.get("object_mode"))
        reason = meta.get("nopython_fallback_reason")
        if reason is not None:
            reason = str(reason)
        ir_path = _disk_ir_path(ir_key)
        if not ir_path.is_file():
            return None
        code_disk = ir_path.read_text(encoding="utf-8")
        # Normalize to in-memory IR form (cache=False) for stable ir_key sharing.
        gen = code_disk.replace(_NJIT_CACHE_TRUE, _NJIT_CACHE_FALSE)
        # Prefer import path for Numba file-cache; fall back to exec.
        fn = _import_disk_module(ir_key, gen, object_mode=object_mode)
        if fn is None:
            if not object_mode and not _HAS_NUMBA:
                raise CompileNumbaRequiredError("numba is required for numeric compile mode (pip install numba)")
            if not object_mode:
                _warm_common_numba_builtins()
            namespace: dict[str, Any] = {
                "__name__": "pynescript_compiled",
                "__builtins__": _restricted_builtins(),
            }
            # Disk file may have cache=True — fine for exec if Numba accepts it.
            exec(code_disk, namespace)  # noqa: S102
            fn = namespace.get("execute_script_compiled")
            if fn is None or not callable(fn):
                return None
        return CompiledScript(
            source=source,
            generated_code=gen,
            execute=fn,
            plot_titles=titles,
            plot_kinds=list(meta.get("kinds") or []),
            plot_attrs=[dict(a or {}) for a in (meta.get("attrs") or [])],
            object_mode=object_mode,
            nopython_fallback_reason=reason,
            host_column_names=host_column_names_from_code(gen),
        )
    except CompileError:
        raise
    except Exception as exc:
        _log.debug("disk compiled load failed: %s", exc, exc_info=True)
        return None


def _exec_generated(
    source: str,
    code: str,
    titles: list[str],
    object_mode: bool,
    *,
    ir_key: str | None = None,
    nopython_fallback_reason: str | None = None,
    plot_kinds: list[str] | None = None,
    plot_attrs: list[dict[str, Any]] | None = None,
) -> CompiledScript:
    """Exec generated module text and bind ``execute_script_compiled``."""
    if not object_mode and not _HAS_NUMBA:
        msg = "numba is required for numeric compile mode (pip install numba)"
        raise CompileNumbaRequiredError(msg)

    if not object_mode:
        _warm_common_numba_builtins()

    fn: Callable[..., Any] | None = None
    if ir_key is not None:
        fn = _import_disk_module(ir_key, code, object_mode=object_mode)

    if fn is None:
        namespace: dict[str, Any] = {
            "__name__": "pynescript_compiled",
            # Restrict builtins so user-derived Pine code cannot reach the
            # filesystem, network, or process through the exec()ed module. This
            # is the same allowlist the disk-module loader pins (single source of
            # truth: ``_RESTRICTED_BUILTINS``).
            "__builtins__": _restricted_builtins(),
        }
        try:
            exec(code, namespace)  # noqa: S102 — intentional compile pipeline
        except Exception as exc:
            raise CompileLoadError(f"exec generated module failed: {exc}") from exc
        fn = namespace.get("execute_script_compiled")
        if fn is None or not callable(fn):
            msg = "generated code missing execute_script_compiled()"
            raise CompileLoadError(msg)

    return CompiledScript(
        source=source,
        generated_code=code,
        execute=fn,
        plot_titles=titles,
        plot_kinds=list(plot_kinds or []),
        plot_attrs=[dict(a or {}) for a in (plot_attrs or [])],
        object_mode=object_mode,
        nopython_fallback_reason=nopython_fallback_reason,
        host_column_names=host_column_names_from_code(code),
    )


def _compile_once(
    source: str,
    *,
    force_object_mode: bool = False,
) -> CompiledScript:
    """Parse → transpile → exec once. Internal helper for :func:`compile_script`.

    When *force_object_mode* is true, :class:`CompilerVisitor` pins object emit
    (nopython recovery path). Requires Numba only if the result stays numeric.
    """
    code, titles, kinds, object_mode, attrs = _transpile_once(source, force_object_mode=force_object_mode)
    ir_key = _sha256_text(code)
    return _exec_generated(source, code, titles, object_mode, ir_key=ir_key, plot_kinds=kinds, plot_attrs=attrs)


def _cache_put(cache: OrderedDict[str, Any], key: str, value: Any, maxsize: int) -> None:
    with _CACHE_LOCK:
        if len(cache) >= maxsize and key not in cache:
            try:
                cache.popitem(last=False)
            except KeyError:
                pass
        cache[key] = value
        cache.move_to_end(key)


def _cache_get(cache: OrderedDict[str, Any], key: str) -> Any | None:
    """Thread-safe LRU get. Returns ``None`` when another thread evicted *key*."""
    with _CACHE_LOCK:
        try:
            cache.move_to_end(key)
        except KeyError:
            return None
        return cache[key]


def _share_compiled(
    source: str,
    base: CompiledScript,
    *,
    titles: list[str],
    kinds: list[str],
    attrs: list[dict[str, Any]],
) -> CompiledScript | None:
    """Clone a cache entry for a new source string sharing the same IR / execute.

    Shares ONLY when the cached entry's wire metadata equals *titles* /
    *kinds* / *attrs* (the new source's own derived or persisted metadata):
    semantically-identical numeric IR can still differ in plot titles and
    constant-folded attrs, and sharing would leak the donor's into the
    sibling payload. On divergence returns ``None`` — callers must fall back
    to a fresh transpile (or keep their already-correct instance).
    """
    if (
        base.plot_titles != list(titles)
        or base.plot_kinds != list(kinds)
        or [dict(a) for a in base.plot_attrs] != [dict(a) for a in attrs]
    ):
        # Metadata-only divergence: same numeric IR, different wire meta.
        return None
    return CompiledScript(
        source=source,
        generated_code=base.generated_code,
        execute=base.execute,
        plot_titles=list(base.plot_titles),
        plot_kinds=list(base.plot_kinds),
        plot_attrs=[dict(a) for a in base.plot_attrs],
        object_mode=base.object_mode,
        nopython_fallback_reason=base.nopython_fallback_reason,
        host_column_names=tuple(base.host_column_names),
    )


def _looks_clean_for_compile(source: str) -> bool:
    """Cheap guard for API/editor scripts that need no corpus sanitization.

    Delegates to the centralized :func:`pynescript.util.corpus_sanitize.
    is_already_clean_pine` so the compile path and the sanitizer fast path
    agree on exactly what counts as "clean Pine" (one ``//@version`` pragma,
    a script declaration, no scrape chrome).
    """
    from pynescript.util.corpus_sanitize import is_already_clean_pine

    return is_already_clean_pine(source)


def _sanitize_source(source: str) -> str:
    """Best-effort corpus sanitize; keep raw source if sanitize fails.

    Refuse the corpus ``_MINIMAL_STUB`` substitution when the caller's raw
    input is not already that stub. Soft-stubbing non-Pine input would turn
    parse failures into a synthetic ``plot(close)`` success under
    ``mode=compile``. Corpus tooling that wants the stub calls
    :func:`sanitize_corpus_source` directly.
    """
    if _looks_clean_for_compile(source):
        # Fast path: looks like clean Pine, so skip the line filter. But the
        # heuristic cannot see truncated-but-plausible Pine (e.g.
        # ``//@version=6\nindicator(``). Parse first; when it fails, fall
        # through to the repairing sanitizer instead of hard-failing.
        try:
            parse(source)
            return source
        except Exception:
            _dbg("clean-looking source failed parse; falling back to sanitize")
    try:
        from pynescript.util.corpus_sanitize import _MINIMAL_STUB
        from pynescript.util.corpus_sanitize import sanitize_corpus_source

        cleaned = sanitize_corpus_source(source)
        stub_norm = _MINIMAL_STUB.rstrip("\n")
        cleaned_norm = cleaned.rstrip("\n")
        if cleaned_norm == stub_norm and source.rstrip("\n") != stub_norm:
            _log.debug("sanitize_corpus_source returned minimal stub; keeping raw so parse fails honestly")
            return source
        return cleaned
    except Exception as exc:
        _log.debug("sanitize_corpus_source failed (using raw): %s", exc)
        return source


def _memory_cache_get(key: str) -> CompiledScript | None:
    return _cache_get(_COMPILE_CACHE, key)


def _memory_cache_store(keys: list[str], compiled: CompiledScript) -> None:
    for key in keys:
        _cache_put(_COMPILE_CACHE, key, compiled, _COMPILE_CACHE_MAX)


def _warm_numeric_or_fallback(
    source: str,
    compiled: CompiledScript,
    *,
    ir_key: str,
    libraries: list[dict[str, Any]] | None = None,
) -> tuple[CompiledScript, str]:
    """Warm njit entry; on nopython failure re-emit object mode.

    Returns ``(compiled, ir_key)`` — *ir_key* may change after object re-emit.
    Never returns a known-broken nopython dispatcher: either warm succeeds,
    object-mode recovery succeeds, or a :class:`CompileError` is raised.
    """
    if compiled.object_mode:
        return compiled, ir_key

    dummy = np.arange(16, dtype=np.float64)
    dummy_t = dummy * 60000.0
    try:
        # First call may load Numba disk cache for nested numba_builtins;
        # recover from corrupt .nbi/.nbc instead of deferring EOFError to run.
        _call_with_numba_cache_recovery(compiled.execute, dummy, dummy, dummy, dummy, dummy, dummy_t)
        return compiled, ir_key
    except Exception as exc:
        if _is_numba_cache_corruption(exc):
            # Recovery already retried once inside _call_with_numba_cache_recovery.
            msg = f"Numba function cache load failed after purge: {exc}"
            raise CompileLoadError(msg) from exc
        if not _is_numba_nopython_failure(exc):
            # Defer non-typing failures to first real run (dummy OHLCV may be
            # unrepresentative). Do not invent results.
            _log.debug(
                "numeric warm-up non-nopython error (deferred to run): %s",
                exc,
                exc_info=True,
            )
            return compiled, ir_key

        reason = _format_fallback_reason(exc)
        _log.info("compile nopython → object mode: %s", reason)
        # Structural recovery: re-emit pure-Python object bar loop.
        try:
            code_o, titles_o, kinds_o, _, attrs_o = _transpile_once(
                source,
                force_object_mode=True,
                libraries=libraries,
            )
            ir_key_o = _sha256_text(code_o)
            recovered = _exec_generated(
                source,
                code_o,
                titles_o,
                True,
                ir_key=None if libraries else ir_key_o,
                nopython_fallback_reason=reason,
                plot_kinds=kinds_o,
                plot_attrs=attrs_o,
            )
        except CompileError:
            raise
        except Exception as rec_exc:
            raise CompileLoadError(
                f"nopython failed and object-mode recovery failed: {rec_exc} (original: {reason})"
            ) from rec_exc
        return recovered, ir_key_o


def _compile_via_disk_index(
    source: str,
    san_key: str,
    cache_keys: list[str],
) -> CompiledScript | None:
    """Cross-process disk-index fast paths for :func:`compile_script`.

    1. Warm-IR reuse: when the persisted source meta points at an IR already
       warmed in-process, clone it — ONLY when its wire metadata (titles /
       kinds / attrs) equals this source's own persisted meta.
    2. Full disk load: rehydrate from this source's meta + IR module; the warm
       dispatcher is shared only on metadata equality, otherwise the
       disk-loaded instance (whose own meta is authoritative) is kept/warmed.

    Returns the compiled script, or ``None`` when neither path applies
    (caller proceeds with a fresh transpile). Metadata-only divergence — same
    numeric IR, different titles/attrs — must never leak donor wire meta into
    a sibling source's payload.
    """
    disk_meta = _read_disk_src_meta(san_key)
    if disk_meta is not None:
        ir_key_meta = str(disk_meta.get("ir_key") or "")
        cached_meta = _cache_get(_IR_CACHE, ir_key_meta) if ir_key_meta else None
        if cached_meta is not None:
            shared = _share_compiled(
                source,
                cached_meta,
                titles=[str(t) for t in (disk_meta.get("titles") or [])],
                kinds=[str(k) for k in (disk_meta.get("kinds") or [])],
                attrs=[dict(a or {}) for a in (disk_meta.get("attrs") or [])],
            )
            if shared is not None:
                _memory_cache_store(cache_keys, shared)
                # Ensure this source hash has a disk index entry too.
                _disk_write_artifacts(
                    source_key=san_key,
                    ir_key=ir_key_meta,
                    code=shared.generated_code,
                    titles=shared.plot_titles,
                    object_mode=shared.object_mode,
                    nopython_fallback_reason=shared.nopython_fallback_reason,
                    kinds=shared.plot_kinds,
                    attrs=shared.plot_attrs,
                )
                return shared

        disk_hit = _try_load_disk_compiled(source, san_key)
        if disk_hit is not None:
            ir_key_d = _sha256_text(disk_hit.generated_code)
            # Another source may have already warmed this IR while we loaded
            # from disk (race-free in single-thread; still cheap to re-check).
            shared_d = None
            cached_d = _cache_get(_IR_CACHE, ir_key_d)
            if cached_d is not None:
                shared_d = _share_compiled(
                    source,
                    cached_d,
                    titles=disk_hit.plot_titles,
                    kinds=disk_hit.plot_kinds,
                    attrs=disk_hit.plot_attrs,
                )
            if shared_d is not None:
                disk_hit = shared_d
            elif not disk_hit.object_mode:
                # Cold own-instance (no warm donor) → warm njit / fall back.
                disk_hit, ir_key_d = _warm_numeric_or_fallback(source, disk_hit, ir_key=ir_key_d)
            _memory_cache_store(cache_keys, disk_hit)
            _cache_put(_IR_CACHE, ir_key_d, disk_hit, _IR_CACHE_MAX)
            _disk_write_artifacts(
                source_key=san_key,
                ir_key=ir_key_d,
                code=disk_hit.generated_code,
                titles=disk_hit.plot_titles,
                object_mode=disk_hit.object_mode,
                nopython_fallback_reason=disk_hit.nopython_fallback_reason,
                kinds=disk_hit.plot_kinds,
                attrs=disk_hit.plot_attrs,
            )
            return disk_hit
    return None


def compile_script(
    source: str,
    *,
    use_cache: bool = True,
    force_object_mode: bool = False,
    libraries: list[dict[str, Any]] | None = None,
) -> CompiledScript:
    """Transpile Pine source and load the compiled entry point.

    Uses Numba when the script is pure-numeric; object-mode (UDT/map/drawing)
    uses a pure-Python numpy bar loop (still much faster than AST walking).

    If nopython JIT warm-up fails (pyobject arrays, unicode ops, …), re-emits
    the same script in object mode so ``mode=compile`` still runs, and sets
    :attr:`CompiledScript.nopython_fallback_reason`.

    Results are cached by source hash (max 128, LRU) so repeated
    ``Runtime.run(..., mode="compile")`` of the same script skips re-transpile
    and re-JIT warm-up. Raw source is probed **before** sanitize so warm hits
    skip sanitizer cost. A secondary IR cache (max 64) reuses an already-warm
    ``execute`` when two sources emit identical generated code (e.g. comment
    diffs). Optional disk cache (see module docstring) reuses modules / Numba
    file cache across process restarts.

    Scraped corpus sources are sanitized on cache miss (same as parse/runtime
    interpret) so docs chrome / Expand stubs do not fail compile-only paths.
    Calls with ``libraries=`` share the same in-memory caches under a
    library-aware key (script + ordered library identities; see
    :func:`_library_cache_key`). Identical inputs reuse the key digest, so a
    warm hit does not re-hash library sources. The disk source index is not
    consulted on that path.
    """
    raw_source = source
    _t_compile0 = time.perf_counter()
    if force_object_mode:
        # Do not poison the numeric cache with a forced object-mode emit.
        use_cache = False

    if libraries:
        # Library inlining changes generated IR for the same source hash, so
        # the plain source-keyed caches can never be reused here. Instead the
        # library path shares ``_COMPILE_CACHE`` / ``_IR_CACHE`` under a
        # library-aware key (see :func:`_library_cache_key`). Disk artifacts
        # stay unwired for this path (``ir_key=None`` below, no
        # ``_disk_write_artifacts``); that is a deliberate follow-up.
        lib_use_cache = use_cache and not force_object_mode
        raw_lib_key = _library_cache_key(raw_source, libraries) if lib_use_cache else ""
        if lib_use_cache:
            hit = _memory_cache_get(raw_lib_key)
            if hit is not None:
                _dbg(
                    "compile_script: MEMORY HIT (library) key=%s chars=%d in %.1fms",
                    raw_lib_key[:12],
                    len(raw_source),
                    (time.perf_counter() - _t_compile0) * 1000.0,
                )
                _stats.count("compile_script.cache", dim="memory_library")
                _stats.latency("compile_script.total", time.perf_counter() - _t_compile0)
                return hit
        lib_source = _sanitize_source(raw_source)
        if lib_use_cache:
            lib_san_key = raw_lib_key if lib_source == raw_source else _library_cache_key(lib_source, libraries)
            lib_cache_keys = [raw_lib_key] if lib_san_key == raw_lib_key else [raw_lib_key, lib_san_key]
        else:
            lib_san_key = ""
            lib_cache_keys = []
        if lib_use_cache and lib_san_key != raw_lib_key:
            hit = _memory_cache_get(lib_san_key)
            if hit is not None:
                # Alias raw → sanitized entry so the next warm hit skips sanitize.
                _memory_cache_store([raw_lib_key], hit)
                _dbg(
                    "compile_script: MEMORY HIT (library, sanitized) key=%s chars=%d in %.1fms",
                    lib_san_key[:12],
                    len(raw_source),
                    (time.perf_counter() - _t_compile0) * 1000.0,
                )
                _stats.count("compile_script.cache", dim="memory_library_sanitized")
                _stats.latency("compile_script.total", time.perf_counter() - _t_compile0)
                return hit
        source = lib_source
        code, titles, kinds, object_mode, attrs = _transpile_once(
            source,
            force_object_mode=force_object_mode,
            libraries=libraries,
        )
        ir_key = _sha256_text(code)
        cached_ir = _cache_get(_IR_CACHE, ir_key) if lib_use_cache else None
        if cached_ir is not None:
            # Same IR sharing rules as the plain path: reuse the warm entry
            # only when wire metadata matches this compile's own meta.
            shared = _share_compiled(source, cached_ir, titles=titles, kinds=kinds, attrs=attrs)
            if shared is not None:
                _memory_cache_store(lib_cache_keys, shared)
                _dbg(
                    "compile_script: IR SHARE HIT (library) ir_key=%s in %.1fms",
                    ir_key[:12],
                    (time.perf_counter() - _t_compile0) * 1000.0,
                )
                _stats.count("compile_script.cache", dim="ir_share_library")
                _stats.latency("compile_script.total", time.perf_counter() - _t_compile0)
                return shared
            _dbg("compile_script: IR share rejected (metadata divergence, library) ir_key=%s", ir_key[:12])

        compiled = _exec_generated(
            source,
            code,
            titles,
            object_mode,
            ir_key=None,
            plot_kinds=kinds,
            plot_attrs=attrs,
        )
        compiled, ir_key = _warm_numeric_or_fallback(source, compiled, ir_key=ir_key, libraries=libraries)
        if lib_use_cache:
            _memory_cache_store(lib_cache_keys, compiled)
            _cache_put(_IR_CACHE, ir_key, compiled, _IR_CACHE_MAX)
        _stats.count("compile_script.cache", dim="miss_library")
        _stats.latency("compile_script.total", time.perf_counter() - _t_compile0)
        return compiled

    # The library path uses its own key and returns above; avoid hashing the
    # whole source twice on that path (warm library hits included).
    raw_key = _sha256_text(raw_source)
    if use_cache:
        hit = _memory_cache_get(raw_key)
        if hit is not None:
            _dbg(
                "compile_script: MEMORY HIT raw_key=%s chars=%d in %.1fms",
                raw_key[:12],
                len(raw_source),
                (time.perf_counter() - _t_compile0) * 1000.0,
            )
            _stats.count("compile_script.cache", dim="memory_raw")
            _stats.latency("compile_script.total", time.perf_counter() - _t_compile0)
            return hit

    source = _sanitize_source(raw_source)
    # Sanitization is usually a no-op; reuse the raw digest instead of hashing
    # the same (possibly multi-MB) source a second time.
    sanitized = source != raw_source
    san_key = _sha256_text(source) if sanitized else raw_key
    cache_keys = [raw_key] if not sanitized else [raw_key, san_key]
    if sanitized:
        _dbg("compile_script: source sanitized raw_key=%s san_key=%s", raw_key[:12], san_key[:12])

    if use_cache and sanitized:
        hit = _memory_cache_get(san_key)
        if hit is not None:
            # Alias raw → sanitized entry so next warm hit skips sanitize.
            _memory_cache_store([raw_key], hit)
            _dbg("compile_script: MEMORY HIT (sanitized alias) san_key=%s", san_key[:12])
            _stats.count("compile_script.cache", dim="memory_sanitized")
            _stats.latency("compile_script.total", time.perf_counter() - _t_compile0)
            return hit

    # Disk source index (cross-process; still warms njit if Numba cache cold).
    # Prefer in-process IR share when the on-disk meta points at an IR we
    # already warmed — avoids a second CPUDispatcher for comment-only source
    # variants. Metadata-gated: divergent donors never share across sources.
    if use_cache:
        shared_disk = _compile_via_disk_index(source, san_key, cache_keys)
        if shared_disk is not None:
            _dbg(
                "compile_script: DISK HIT san_key=%s in %.1fms",
                san_key[:12],
                (time.perf_counter() - _t_compile0) * 1000.0,
            )
            _stats.count("compile_script.cache", dim="disk")
            _stats.latency("compile_script.total", time.perf_counter() - _t_compile0)
            return shared_disk

    code, titles, kinds, object_mode, attrs = _transpile_once(source, force_object_mode=force_object_mode)
    ir_key = _sha256_text(code)
    _dbg(
        "compile_script: transpiled san_key=%s ir_key=%s object_mode=%s plots=%d chars=%d",
        san_key[:12],
        ir_key[:12],
        object_mode,
        len(titles),
        len(code),
    )

    # Same generated IR as a prior script → reuse warm njit callable, but only
    # when its wire metadata matches this source's freshly derived meta:
    # metadata-only divergence (same numeric IR, different titles/attrs) must
    # fall through to a fresh transpile instead of leaking the donor's meta.
    cached_ir = _cache_get(_IR_CACHE, ir_key) if use_cache else None
    if cached_ir is not None:
        shared = _share_compiled(source, cached_ir, titles=titles, kinds=kinds, attrs=attrs)
        if shared is not None:
            _memory_cache_store(cache_keys, shared)
            _disk_write_artifacts(
                source_key=san_key,
                ir_key=ir_key,
                code=shared.generated_code,
                titles=shared.plot_titles,
                object_mode=shared.object_mode,
                nopython_fallback_reason=shared.nopython_fallback_reason,
                kinds=shared.plot_kinds,
                attrs=shared.plot_attrs,
            )
            _dbg(
                "compile_script: IR SHARE HIT ir_key=%s in %.1fms",
                ir_key[:12],
                (time.perf_counter() - _t_compile0) * 1000.0,
            )
            _stats.count("compile_script.cache", dim="ir_share")
            _stats.latency("compile_script.total", time.perf_counter() - _t_compile0)
            return shared
        _dbg("compile_script: IR share rejected (metadata divergence) ir_key=%s", ir_key[:12])

    compiled = _exec_generated(source, code, titles, object_mode, ir_key=ir_key, plot_kinds=kinds, plot_attrs=attrs)
    _stats.count("compile_script.cache", dim="miss")
    compiled, ir_key = _warm_numeric_or_fallback(source, compiled, ir_key=ir_key)
    _dbg(
        "compile_script: BUILT ir_key=%s object_mode=%s nopython_fallback=%s in %.1fms",
        ir_key[:12],
        compiled.object_mode,
        compiled.nopython_fallback_reason,
        (time.perf_counter() - _t_compile0) * 1000.0,
    )
    _stats.latency("compile_script.total", time.perf_counter() - _t_compile0)
    _stats.latency("compile_script.miss", time.perf_counter() - _t_compile0)

    if use_cache:
        _memory_cache_store(cache_keys, compiled)
        _cache_put(_IR_CACHE, ir_key, compiled, _IR_CACHE_MAX)
        _disk_write_artifacts(
            source_key=san_key,
            ir_key=ir_key,
            code=compiled.generated_code,
            titles=compiled.plot_titles,
            object_mode=compiled.object_mode,
            nopython_fallback_reason=compiled.nopython_fallback_reason,
            kinds=compiled.plot_kinds,
            attrs=compiled.plot_attrs,
        )
    return compiled


def run_script(
    source: str,
    open_: np.ndarray | list[float],
    high: np.ndarray | list[float],
    low: np.ndarray | list[float],
    close: np.ndarray | list[float],
    volume: np.ndarray | list[float] | None = None,
) -> dict[str, np.ndarray]:
    """One-shot compile + run (re-compiles every call — prefer :func:`compile_script`).

    Return type annotation is the common plot map; object-mode may also include
    non-array extras (``__drawings``, strategy fields) as documented on
    :meth:`CompiledScript.run`.
    """
    return compile_script(source).run(open_, high, low, close, volume)
