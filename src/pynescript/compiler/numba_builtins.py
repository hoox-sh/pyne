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

"""Runtime helpers star-imported by :class:`CompilerVisitor` prologs.

There is no central dict registry: generated modules do
``from pynescript.compiler.numba_builtins import *``. Names must therefore be
public (no leading underscore) when the emitter references them.

Layers (what this module “registers” for the compile path)
----------------------------------------------------------
1. **njit TA / series kernels** (``@numba.njit(cache=True)``):
   ``numba_sma``, ``numba_ema``, ``numba_rsi``, ``numba_macd``, … plus
   expression helpers ``numba_nz``, ``numba_store``, ``numba_store_src``,
   crossover/math scalars. Signature convention is usually
   ``(series…, params…, bar_index i)``; warm-up bars return ``np.nan``.

2. **Incremental ``*_inc`` kernels** (amortized O(1) per bar):
   ``numba_sma_inc``, ``numba_ema_inc``, ``numba_atr_inc``, … take a small
   float state vector ``st`` allocated by the visitor (``__ema0_st``, …).
   Used when the emitter can prove fixed-size TA state.

3. **Object-mode coercion / safety** (pure Python, never under njit):
   ``safe_float``, ``safe_int``, ``safe_period``, ``safe_len``, ``safe_iter``,
   ``safe_iter_pairs``, ``safe_sum`` / ``safe_max`` / ``safe_min``, ``na_num``
   (None→nan for arithmetic), ``nz_py`` (unicode-safe nz), ``store_src_py``,
   ``udt_index``, ``pine_raise``, ``pine_int`` / ``pine_bool`` / ``pine_string``
   (Pine ``int()``/``bool()``/``string()`` casts; ``safe_int`` stays NaN→0),
   list/matrix mutators (``safe_list_*``, ``matrix_set``, ``matrix_*``),
   array stats (``array_mode``, ``array_range``, …).

Numba constraints
-----------------
- nopython kernels use only float64 series + scalars; no dicts/lists/str.
- Object mode reuses the same import * and may call both njit and Python
  helpers (Numba dispatches Python callables when not nested inside njit).
- Scalar math wrappers (``numba_max`` / ``numba_min`` / ``numba_abs`` / …)
  coerce Python ``None`` (object-mode UDT fields / stub getters) to ``nan``
  before the ``@njit(cache=True)`` inner so nopython helpers never see ``none``.
- Prefer matching interpret-path seeding (EMA/ATR notes on individual kernels).

Matrix / na
-----------
Matrices are list-of-lists handles. ``na_num`` / ``safe_float`` map Pine
``na``/handles to float NaN so bar-loop arithmetic and plot stores never raise.
"""

from __future__ import annotations

import os
import re

import numba
import numpy as np


# Sanity cap for ``array.set`` growth. Pine arrays are lists; a script that
# sets index 999_999 in a loop can pin tens of MB per array before the runtime
# timeout fires. Operators can raise this for legitimate large-array scripts.
_ARRAY_MAX_GROW = int(os.environ.get("PYNE_ARRAY_MAX_GROW", "100000") or 100000)


@numba.njit(cache=True)
def numba_sma(arr, period, i):
    """Simple moving average of last ``period`` bars ending at ``i``; else na."""
    period = int(period)
    if period <= 0 or i < period - 1:
        return np.nan
    sum_val = 0.0
    for j in range(period):
        val = arr[i - j]
        if np.isnan(val):
            return np.nan
        sum_val += val
    return sum_val / period


@numba.njit(cache=True)
def numba_ema(arr, period, i):
    """EMA with SMA seed, then recursive to ``i``.

    Seeds on the earliest window of ``period`` consecutive non-NaN samples
    ending at index ``s`` where ``period-1 <= s <= i``. Leading NaNs (e.g.
    nested EMA of a warm-up series, TR with bar-0 na) no longer poison the
    seed forever. Once seeded, NaN inputs propagate NaN through the recursion.

    Dual-host note: Runtime interpret (full ``_ema`` and ``_ema_inc_update``)
    use the same SMA seed (na until ``period`` finite samples). Prefer this
    path when comparing interpret vs compile plots.
    """
    period = int(period)
    if period <= 0 or i < period - 1:
        return np.nan
    alpha = 2.0 / (period + 1.0)
    seed_end = -1
    ema = np.nan
    for s in range(period - 1, i + 1):
        sum_val = 0.0
        ok = True
        start = s - period + 1
        for k in range(period):
            v = arr[start + k]
            if np.isnan(v):
                ok = False
                break
            sum_val += v
        if ok:
            seed_end = s
            ema = sum_val / period
            break
    if seed_end < 0:
        return np.nan
    for j in range(seed_end + 1, i + 1):
        ema = alpha * arr[j] + (1.0 - alpha) * ema
    return ema


@numba.njit(cache=True)
def numba_rma(arr, period, i):
    """Wilder RMA: SMA seed on first all-finite window, then recursive.

    Same NaN-window-safe seed as ``numba_ema`` (leading NaNs shift the seed).
    Required for expanded ADX/DMI scripts (``ta.rma(plusDM)`` / ``ta.rma(ta.tr)``)
    where bar-0 is na — the old seed at ``period-1`` summed NaN forever and
    left compile ADX stuck at ~0 after warmup.
    After seed, NaN inputs hold the previous RMA (interpret ``_rma`` parity).
    """
    period = int(period)
    if period <= 0 or i < period - 1:
        return np.nan
    alpha = 1.0 / period
    seed_end = -1
    rma = np.nan
    for s in range(period - 1, i + 1):
        ssum = 0.0
        ok = True
        start = s - period + 1
        for k in range(period):
            v = arr[start + k]
            if np.isnan(v):
                ok = False
                break
            ssum += v
        if ok:
            seed_end = s
            rma = ssum / period
            break
    if seed_end < 0:
        return np.nan
    for j in range(seed_end + 1, i + 1):
        v = arr[j]
        if not np.isnan(v):
            rma = alpha * v + (1.0 - alpha) * rma
    return rma


@numba.njit(cache=True)
def numba_rsi(arr, period, i):
    """Wilder RSI: SMA seed of first ``period`` deltas, then RMA of gain/loss.

    Matches interpret ``_rsi`` / ``_rsi_inc_update`` and reference Pine ``ta.rsi``.
    First valid bar is ``i == period`` (``period`` deltas need ``period+1`` prices).
    """
    period = int(period)
    if period <= 0 or i < period:
        return np.nan
    # Seed: simple average of first ``period`` deltas (bars 1..period)
    avg_gain = 0.0
    avg_loss = 0.0
    for j in range(1, period + 1):
        delta = arr[j] - arr[j - 1]
        if delta >= 0.0:
            avg_gain += delta
        else:
            avg_loss -= delta
    avg_gain /= period
    avg_loss /= period
    alpha = 1.0 / period
    for j in range(period + 1, i + 1):
        delta = arr[j] - arr[j - 1]
        gain = delta if delta >= 0.0 else 0.0
        loss = -delta if delta < 0.0 else 0.0
        avg_gain = alpha * gain + (1.0 - alpha) * avg_gain
        avg_loss = alpha * loss + (1.0 - alpha) * avg_loss
    if avg_loss == 0.0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


@numba.njit(cache=True)
def numba_highest(arr, period, i):
    """Highest over the last ``period`` bars ending at ``i``.

    Matches interpret ``_highest`` / ``_highest_inc_update``: requires a full
    window (``i >= period - 1``); partial history returns NaN. NaN samples in
    the window are skipped (max of finite values; all-NaN → NaN).
    """
    period = int(period)
    if period <= 0 or i < 0 or i < period - 1:
        return np.nan
    start = i - period + 1
    m = np.nan
    for j in range(start, i + 1):
        v = arr[j]
        if np.isnan(v):
            continue
        if np.isnan(m) or v > m:
            m = v
    return m


@numba.njit(cache=True)
def numba_lowest(arr, period, i):
    """Lowest over the last ``period`` bars ending at ``i``.

    Matches interpret ``_lowest`` / ``_lowest_inc_update``: full window required
    (``i >= period - 1``); partial history → NaN. NaN samples skipped.
    """
    period = int(period)
    if period <= 0 or i < 0 or i < period - 1:
        return np.nan
    start = i - period + 1
    m = np.nan
    for j in range(start, i + 1):
        v = arr[j]
        if np.isnan(v):
            continue
        if np.isnan(m) or v < m:
            m = v
    return m


@numba.njit(cache=True)
def numba_stdev(arr, period, i):
    """Population standard deviation (n) over last ``period`` bars ending at ``i``."""
    period = int(period)
    if period <= 1 or i < period - 1:
        return np.nan
    mean = 0.0
    for j in range(period):
        mean += arr[i - j]
    mean /= period
    var = 0.0
    for j in range(period):
        d = arr[i - j] - mean
        var += d * d
    var /= period
    return np.sqrt(var)


@numba.njit(cache=True)
def numba_atr(high, low, close, period, i):
    """ATR = Wilder RMA of true range (reference ``ta.rma(ta.tr(true), length)``).

    Dual-host aligned with interpret ``_atr`` / ``_atr_inc_update``. The first
    bar's TR is ``high - low``, so the first ATR lands at ``i == period - 1``.
    """
    period = int(period)
    if period <= 0 or i < period - 1:
        return np.nan
    # SMA seed of the first ``period`` TRs (bar 0 = high - low).
    ssum = high[0] - low[0]
    for j in range(1, period):
        ssum += max(
            high[j] - low[j],
            abs(high[j] - close[j - 1]),
            abs(low[j] - close[j - 1]),
        )
    rma = ssum / period
    alpha = 1.0 / period
    for j in range(period, i + 1):
        tr = max(
            high[j] - low[j],
            abs(high[j] - close[j - 1]),
            abs(low[j] - close[j - 1]),
        )
        rma = alpha * tr + (1.0 - alpha) * rma
    return rma


@numba.njit(cache=True)
def numba_change(arr, length, i):
    """Difference ``arr[i] - arr[i - length]``; na when history is short."""
    length = int(length)
    if length <= 0 or i < length:
        return np.nan
    return arr[i] - arr[i - length]


@numba.njit(cache=True)
def numba_pvt_inc(close, vol, i, st):
    """Price Volume Trend (incremental): cum((c-c1)/c1 * volume).

    ``st[0]`` holds previous PVT, ``st[1]`` previous bar index for catch-up.
    """
    if i <= 0:
        st[0] = 0.0
        st[1] = float(i)
        return 0.0
    prev_i = int(st[1]) if not np.isnan(st[1]) else -1
    if prev_i == i:
        return st[0]
    if prev_i != i - 1:
        pvt = 0.0
        for j in range(1, i + 1):
            c0 = close[j - 1]
            if c0 == 0.0 or np.isnan(c0) or np.isnan(close[j]) or np.isnan(vol[j]):
                continue
            pvt = pvt + ((close[j] - c0) / c0) * vol[j]
        st[0] = pvt
        st[1] = float(i)
        return pvt
    c0 = close[i - 1]
    if c0 == 0.0 or np.isnan(c0) or np.isnan(close[i]) or np.isnan(vol[i]):
        st[1] = float(i)
        return st[0]
    pvt = st[0] + ((close[i] - c0) / c0) * vol[i]
    st[0] = pvt
    st[1] = float(i)
    return pvt


def safe_tonumber(x):
    """Parse Pine str.tonumber — non-numeric / empty → NaN."""
    try:
        if x is None:
            return np.nan
        s = str(x).strip()
        if s == "" or s.lower() in ("nan", "none", "na"):
            return np.nan
        return float(s)
    except (TypeError, ValueError):
        return np.nan


@numba.njit(cache=True)
def numba_bb(arr, period, mult, i):
    """Return (middle, upper, lower) Bollinger bands (reference Pine order)."""
    period = int(period)
    mid = numba_sma(arr, period, i)
    sd = numba_stdev(arr, period, i)
    if np.isnan(mid) or np.isnan(sd):
        return np.nan, np.nan, np.nan
    return mid, mid + mult * sd, mid - mult * sd


@numba.njit(cache=True)
def numba_kc(src, high, low, close, period, mult, i):
    """Keltner Channels: ``(middle, upper, lower)`` at bar ``i``.

    Reference / interpret: middle = EMA(src, period), bands = mid ± mult * ATR.
    ATR is Wilder RMA of TR (Wave B). Dual-host with ``_kc_inc_update``:
    while ATR is still warming (``na``/None), band width is 0 so upper=lower=mid.
    """
    period = int(period)
    mid = numba_ema(src, period, i)
    atr = numba_atr(high, low, close, period, i)
    if np.isnan(mid):
        return np.nan, np.nan, np.nan
    # Interpret inc: atr None → width 0 (bands collapse to mid until ATR seeds)
    atr_f = 0.0 if np.isnan(atr) else atr
    width = float(mult) * atr_f
    return mid, mid + width, mid - width


@numba.njit(cache=True)
def numba_macd(arr, fast, slow, signal, i):
    """Return (macd, signal, hist) at bar ``i`` in a single O(i) pass.

    Fast/slow/signal EMAs all use SMA seed (interpret ``_ema`` / ``_macd_inc``).
    Signal seeds on the first ``signal`` finite MACD samples (from ``slow-1``).
    Warm-up returns nan (never 0). Must not nest per-bar EMA rebuilds.
    """
    fast = int(fast)
    slow = int(slow)
    signal = int(signal)
    if fast <= 0 or slow <= 0 or signal <= 0 or i < slow - 1:
        return np.nan, np.nan, np.nan

    alpha_f = 2.0 / (fast + 1.0)
    alpha_s = 2.0 / (slow + 1.0)
    alpha_sig = 2.0 / (signal + 1.0)

    sum_f = 0.0
    for j in range(fast):
        sum_f += arr[j]
    ema_f = sum_f / fast

    sum_s = 0.0
    for j in range(slow):
        sum_s += arr[j]
    ema_s = sum_s / slow

    # Advance fast EMA from index ``fast`` through ``slow-1`` so both sit at slow-1
    for j in range(fast, slow):
        ema_f = alpha_f * arr[j] + (1.0 - alpha_f) * ema_f

    seed_sum = 0.0
    seed_n = 0
    sig = np.nan
    macd_val = ema_f - ema_s
    for j in range(slow - 1, i + 1):
        if j >= slow:
            ema_f = alpha_f * arr[j] + (1.0 - alpha_f) * ema_f
            ema_s = alpha_s * arr[j] + (1.0 - alpha_s) * ema_s
        macd_val = ema_f - ema_s
        if seed_n < signal:
            seed_sum += macd_val
            seed_n += 1
            if seed_n == signal:
                sig = seed_sum / signal
        else:
            sig = alpha_sig * macd_val + (1.0 - alpha_sig) * sig

    if seed_n < signal:
        return macd_val, np.nan, np.nan
    return macd_val, sig, macd_val - sig


def _is_plain_float(x):
    """True for CPython ``float`` / ``np.float64`` (skip ``safe_float``)."""
    t = type(x)
    return t is float or t is np.float64


def _as_njit_float(x):
    """Coerce to float64 for njit scalars; ``None``/NA/handles → nan."""
    return x if _is_plain_float(x) else safe_float(x)


def _register_njit_overload(py_fn, jit_fn):
    """Keep nopython callers on the jit inner (Python path is the None-safe wrap)."""
    n = py_fn.__code__.co_argcount

    if n == 1:

        def ol(val):
            def impl(val):
                return jit_fn(val)

            return impl
    else:

        def ol(a, b):
            def impl(a, b):
                return jit_fn(a, b)

            return impl

    numba.extending.overload(py_fn)(ol)


@numba.njit(cache=True)
def _numba_nz_jit(val, replacement):
    """nopython ``nz`` / ``fixnan``: replace float NaN only (not unicode-safe)."""
    if np.isnan(val):
        return replacement
    return val


def numba_nz(val, replacement):
    """``nz``; None/NA → nan then replace (object-mode UDT fields)."""
    fv = _as_njit_float(val)
    fr = _as_njit_float(replacement)
    return _numba_nz_jit(fv, fr)


@numba.njit(cache=True)
def numba_fixnan(arr, i):
    """Last non-NaN sample at or before ``i`` (reference Pine ``fixnan``).

    Pine carries the last real value forward and leaves a leading ``na`` run
    as ``na`` (it does not seed with 0). A backward scan keeps rewind / replay
    correct without extra per-call-site state.
    """
    if i < 0:
        return np.nan
    for j in range(i, -1, -1):
        v = arr[j]
        if not np.isnan(v):
            return v
    return np.nan


_register_njit_overload(numba_nz, _numba_nz_jit)


@numba.njit(cache=True)
def _numba_safe_div_jit(a, b):
    """Pine division: zero / non-finite divisor → na. Single-eval of both args."""
    if b == 0.0 or np.isnan(b):
        return np.nan
    return a / b


def numba_safe_div(a, b):
    """Pine division; None/NA → nan (object-mode UDT fields)."""
    fa = _as_njit_float(a)
    fb = _as_njit_float(b)
    return _numba_safe_div_jit(fa, fb)


_register_njit_overload(numba_safe_div, _numba_safe_div_jit)


@numba.njit(cache=True)
def _numba_safe_mod_jit(a, b):
    """Pine modulo: zero / non-finite divisor → na. Single-eval of both args.

    Cast to float64 before ``np.fmod``. Numba's integer ``fmod`` is wrong
    (``fmod(-7, 3)`` lowers to ``0``, ``fmod(7, -3)`` to ``7``). Dividend sign
    matches Pine / C ``fmod``, not Python's divisor-signed ``%``.
    """
    a = np.float64(a)
    b = np.float64(b)
    if b == 0.0 or np.isnan(b):
        return np.nan
    return np.fmod(a, b)


def numba_safe_mod(a, b):
    """Pine modulo; None/NA → nan (object-mode UDT fields)."""
    fa = _as_njit_float(a)
    fb = _as_njit_float(b)
    return _numba_safe_mod_jit(fa, fb)


_register_njit_overload(numba_safe_mod, _numba_safe_mod_jit)


@numba.njit(cache=True)
def _numba_round_jit(x, digits):
    """Pine ``math.round``. NaN value → na. NaN precision → 0 decimals.

    ``np.round`` is half-to-even, matching the interpreter's ``round``.
    """
    if np.isnan(x):
        return np.nan
    d = 0.0 if np.isnan(digits) else digits
    return np.round(x, int(d))


def numba_round(x, digits=0.0):
    """``math.round``; None/NA → nan (object-mode values)."""
    return _numba_round_jit(_as_njit_float(x), _as_njit_float(digits))


_register_njit_overload(numba_round, _numba_round_jit)


@numba.njit(cache=True)
def _numba_log_jit(n, base):
    """Change-of-base log. Non-positive args or base 1 → na. Single-eval."""
    if np.isnan(n) or np.isnan(base) or n <= 0.0 or base <= 0.0 or base == 1.0:
        return np.nan
    return np.log(n) / np.log(base)


def numba_log(n, base):
    """``math.log(n, base)``; None/NA → nan."""
    return _numba_log_jit(_as_njit_float(n), _as_njit_float(base))


_register_njit_overload(numba_log, _numba_log_jit)


@numba.njit(cache=True)
def _numba_pow_jit(a, b):
    """Power with na propagation. IEEE ``nan ** 0`` is 1; Pine ``na`` stays na."""
    if np.isnan(a) or np.isnan(b):
        return np.nan
    return a**b


def numba_pow(a, b):
    """``math.pow``; None/NA → nan."""
    return _numba_pow_jit(_as_njit_float(a), _as_njit_float(b))


_register_njit_overload(numba_pow, _numba_pow_jit)


@numba.njit(cache=True)
def _pine_iff_jit(cond, a, b):
    """``iff``. NaN condition → na. Both branches are already evaluated.

    The interpreter evaluates ``iff`` arguments before the call. A walrus
    ternary does not type-check under Numba when the condition is a bool
    (``close > open``).
    """
    # ``np.float64`` so a bool condition (``close > open``) is not a NaN,
    # while a float NaN still is. ``cond != cond`` does not type-check cleanly
    # across those specializations and trips identical-comparison checks.
    if np.isnan(np.float64(cond)):
        return np.nan
    if cond:
        return a
    return b


def pine_iff(cond, a, b):
    """``iff`` for object mode (``None`` is na) and as the nopython overload."""
    if cond is None:
        return np.nan
    if isinstance(cond, (float, np.floating)) and np.isnan(cond):
        return np.nan
    return a if cond else b


def _ol_pine_iff(cond, a, b):
    def impl(cond, a, b):
        return _pine_iff_jit(cond, a, b)

    return impl


numba.extending.overload(pine_iff)(_ol_pine_iff)


@numba.njit(cache=True)
def numba_accdist_inc(high, low, close, vol, i, st):
    """Cumulative Chaikin Accumulation/Distribution. ``st``: [sum, last_i].

    Matches interpret ``_accdist`` / reference ``ta.accdist``: CLV * volume accumulated.
    """
    if i < 0:
        return np.nan
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = 0.0
    s = 0.0 if np.isnan(st[0]) or last < 0 else st[0]
    for j in range(last + 1, i + 1):
        h = high[j]
        l_ = low[j]
        c = close[j]
        v = vol[j]
        if np.isnan(h) or np.isnan(l_) or np.isnan(c):
            continue
        vv = 0.0 if np.isnan(v) else v
        rng = h - l_
        if rng == 0.0:
            clv = 0.0
        else:
            clv = ((c - l_) - (h - c)) / rng
        s += clv * vv
    st[0] = s
    st[1] = float(i)
    return s


def nz_py(val, replacement=0.0):
    """Object-mode ``nz`` / ``fixnan`` stub — never calls ``isnan`` on unicode.

    Used when the compiler has already forced object mode or the value may be
    a color/string/UDT handle. Numba's ``numba_nz`` rejects ``unicode_type``.
    """
    if val is None:
        return replacement
    # Fast path: Python float NaN
    if isinstance(val, float) and val != val:
        return replacement
    # Strings, colors, dicts, lists — pass through (never isnan)
    if isinstance(val, (str, bytes, dict, list, tuple, set)):
        return val
    try:
        if isinstance(val, (int, np.integer, bool, np.bool_)):
            return val
        if isinstance(val, (np.floating,)):
            f = float(val)
            if f != f:
                return replacement
            return f
        # Avoid np.isnan on object/unicode (raises / TypingError under njit paths)
        if isinstance(val, (np.ndarray,)) and getattr(val, "dtype", None) is not None:
            return replacement if val.size == 0 else nz_py(val.reshape(-1)[0], replacement)
    except Exception:
        return replacement
    return val


@numba.njit(cache=True)
def numba_store(arr, i, value):
    """Write ``value`` into ``arr[i]`` and return it.

    Expression-safe substitute for ``arr[i] = value`` so ``plot()`` can appear
    inside dict/call arguments (e.g. ``fill(plot(a), plot(b))``).
    """
    arr[i] = value
    return value


@numba.njit(cache=True)
def numba_store_src(dst, val, i):
    """Write scalar ``val`` into ``dst[i]`` and return ``dst`` for TA consumers.

    Materializes expression sources (e.g. ``math.abs(mom)``, ``close * 2``)
    into a synthetic series so ``numba_ema`` / ``numba_sma`` can index history.
    Uses ``val + 0.0`` so bool/int promote under nopython.
    """
    v = val + 0.0
    if v != v:  # NaN
        dst[i] = np.nan
    else:
        dst[i] = v
    return dst


@numba.njit(cache=True)
def var_init_fresh(flag):
    """True the first time a ``var`` declaration executes.

    ``flag`` is a length-1 float64 buffer, ``nan`` until this call, then
    ``0.0``. A ``var`` first reached after bar 0 still captures its
    initializer. ``varip`` does not use this.
    """
    fresh = np.isnan(flag[0])
    flag[0] = 0.0
    return fresh


@numba.njit(cache=True)
def numba_history_store(arr, i, value, off):
    """Store this bar's value and return the value ``off`` bars back.

    ``ta.sma(close, 5)[1]`` and ``ta.lowest(src, len)[off]`` have no named
    series. The subscript writes the current result, then reads the offset.
    A negative offset (including the ``na`` sentinel ``-1``) is ``na``, not
    a future bar.
    """
    arr[i] = value + 0.0
    if off < 0:
        return np.nan
    j = i - off
    if j < 0 or j >= arr.shape[0]:
        return np.nan
    return arr[j]


@numba.njit(cache=True)
def _numba_abs_jit(val):
    """Absolute value of a scalar (nopython ``math.abs``)."""
    if val < 0.0:
        return -val
    return val


def numba_abs(val):
    """Scalar abs; None/NA → nan (object-mode UDT fields)."""
    fv = safe_float(val) if not _is_plain_float(val) else val
    return _numba_abs_jit(fv)


_register_njit_overload(numba_abs, _numba_abs_jit)


@numba.njit(cache=True)
def _numba_max_jit(a, b):
    """Scalar maximum; na/NaN propagates (reference Pine ``math.max``)."""
    if np.isnan(a) or np.isnan(b):
        return np.nan
    if a > b:
        return a
    return b


def numba_max(a, b):
    """Scalar max; None/NA propagates like interpret ``math.max``."""
    fa = safe_float(a) if not _is_plain_float(a) else a
    fb = safe_float(b) if not _is_plain_float(b) else b
    return _numba_max_jit(fa, fb)


_register_njit_overload(numba_max, _numba_max_jit)


@numba.njit(cache=True)
def _numba_min_jit(a, b):
    """Scalar minimum; na/NaN propagates (reference Pine ``math.min``)."""
    if np.isnan(a) or np.isnan(b):
        return np.nan
    if a < b:
        return a
    return b


def numba_min(a, b):
    """Scalar min; None/NA propagates like interpret ``math.min``."""
    fa = safe_float(a) if not _is_plain_float(a) else a
    fb = safe_float(b) if not _is_plain_float(b) else b
    return _numba_min_jit(fa, fb)


_register_njit_overload(numba_min, _numba_min_jit)


@numba.njit(cache=True)
def numba_crossover(a, b, i):
    """True when series ``a`` crosses over series ``b`` on bar ``i``."""
    if i < 1:
        return False
    return a[i] > b[i] and a[i - 1] <= b[i - 1]


@numba.njit(cache=True)
def numba_crossunder(a, b, i):
    """True when series ``a`` crosses under series ``b`` on bar ``i``."""
    if i < 1:
        return False
    return a[i] < b[i] and a[i - 1] >= b[i - 1]


@numba.njit(cache=True)
def numba_crossover_scalar(a, level, i):
    """True when series ``a`` crosses over constant ``level``."""
    if i < 1:
        return False
    return a[i] > level and a[i - 1] <= level


@numba.njit(cache=True)
def numba_crossunder_scalar(a, level, i):
    """True when series ``a`` crosses under constant ``level``."""
    if i < 1:
        return False
    return a[i] < level and a[i - 1] >= level


@numba.njit(cache=True)
def numba_tr(high, low, close, i, handle_na=False):
    """True range at bar ``i``.

    ``handle_na=True`` seeds bar 0 with ``high - low`` (``ta.tr(true)``);
    the default leaves bar 0 as NaN.
    """
    if i < 1:
        if handle_na and i == 0:
            return high[0] - low[0]
        return np.nan
    return max(
        high[i] - low[i],
        abs(high[i] - close[i - 1]),
        abs(low[i] - close[i - 1]),
    )


@numba.njit(cache=True)
def numba_cum(arr, i):
    """Running sum of ``arr[0..i]`` (NaNs treated as 0)."""
    s = 0.0
    for j in range(i + 1):
        v = arr[j]
        if not np.isnan(v):
            s += v
    return s


@numba.njit(cache=True)
def numba_cum_expr(state_arr, val, i):
    """Running sum of a per-bar scalar expression (NaNs treated as 0).

    Used when ``cum(expr)`` cannot pass a pure series array (e.g. ternaries).
    ``state_arr`` is a synthetic series allocated by the compiler; this bar's
    value is written then returned so the assign target gets the cumulative.
    """
    v = 0.0 if np.isnan(val) else val
    if i <= 0:
        state_arr[0] = v
        return v
    prev = state_arr[i - 1]
    if np.isnan(prev):
        prev = 0.0
    s = prev + v
    state_arr[i] = s
    return s


def _is_f64_1d(a):
    """True for C-contiguous-or-not 1d float64 series (nopython valuewhen path)."""
    return isinstance(a, np.ndarray) and a.ndim == 1 and a.dtype == np.float64


def _valuewhen_cond_true(c):
    """Object-mode condition: na/0/False skip; never ``isnan`` on unicode."""
    if c is None:
        return False
    if isinstance(c, (str, bytes, dict, list, tuple, set)):
        return bool(c)
    try:
        f = float(c)
    except (TypeError, ValueError):
        return bool(c)
    return not np.isnan(f) and f != 0.0


def _valuewhen_py(cond_arr, src_arr, occ, i):
    """Python occ-th true scan; ``src`` may be string/color/UDT object cells."""
    try:
        occ_i = int(occ)
        idx = int(i)
    except (TypeError, ValueError):
        return np.nan
    if occ_i < 0 or idx < 0:
        return np.nan
    try:
        n = min(len(cond_arr), len(src_arr))
    except TypeError:
        return np.nan
    if n <= 0:
        return np.nan
    if idx >= n:
        idx = n - 1
    left = occ_i
    for j in range(idx, -1, -1):
        if not _valuewhen_cond_true(cond_arr[j]):
            continue
        if left == 0:
            return src_arr[j]
        left -= 1
    return np.nan


@numba.njit(cache=True)
def _numba_valuewhen_jit(cond_arr, src_arr, occ, i):
    """Return source at the ``occ``-th most recent true condition (0 = latest)."""
    occ = int(occ)
    if occ < 0:
        return np.nan
    left = occ
    for j in range(i, -1, -1):
        c = cond_arr[j]
        if np.isnan(c) or c == 0.0:
            continue
        if left == 0:
            return src_arr[j]
        left -= 1
    return np.nan


def numba_valuewhen(cond_arr, src_arr, occ, i):
    """valuewhen; object-dtype series use a Python scan (not njit pyobject)."""
    if _is_f64_1d(cond_arr) and _is_f64_1d(src_arr):
        return _numba_valuewhen_jit(cond_arr, src_arr, occ, i)
    return _valuewhen_py(cond_arr, src_arr, occ, i)


def _ol_numba_valuewhen(cond_arr, src_arr, occ, i):
    def impl(cond_arr, src_arr, occ, i):
        return _numba_valuewhen_jit(cond_arr, src_arr, occ, i)

    return impl


numba.extending.overload(numba_valuewhen)(_ol_numba_valuewhen)


@numba.njit(cache=True)
def _numba_pivothigh_jit(arr, left, right, i):
    """Pivot high confirmed at bar ``i`` (center = i - right)."""
    left = int(left)
    right = int(right)
    if left < 0 or right < 0:
        return np.nan
    c = i - right
    if c < left or i < left + right:
        return np.nan
    val = arr[c]
    if np.isnan(val):
        return np.nan
    for j in range(c - left, c + right + 1):
        if j == c:
            continue
        other = arr[j]
        if np.isnan(other):
            continue
        # Tie on the left still confirms; the right side must be strictly lower.
        if j < c:
            if other > val:
                return np.nan
        elif other >= val:
            return np.nan
    return val


def numba_pivothigh(arr, left, right, i):
    """Pivot high; NaN/None lengths → na (not ``int(nan)``)."""
    fl = pine_int(left)
    fr = pine_int(right)
    if fl != fl or fr != fr:
        return np.nan
    if not _is_f64_1d(arr):
        return np.nan
    return _numba_pivothigh_jit(arr, int(fl), int(fr), i)


def _ol_numba_pivothigh(arr, left, right, i):
    def impl(arr, left, right, i):
        return _numba_pivothigh_jit(arr, left, right, i)

    return impl


numba.extending.overload(numba_pivothigh)(_ol_numba_pivothigh)


@numba.njit(cache=True)
def _numba_pivotlow_jit(arr, left, right, i):
    """Pivot low confirmed at bar ``i`` (center = i - right)."""
    left = int(left)
    right = int(right)
    if left < 0 or right < 0:
        return np.nan
    c = i - right
    if c < left or i < left + right:
        return np.nan
    val = arr[c]
    if np.isnan(val):
        return np.nan
    for j in range(c - left, c + right + 1):
        if j == c:
            continue
        other = arr[j]
        if np.isnan(other):
            continue
        # Tie on the left still confirms; the right side must be strictly higher.
        if j < c:
            if other < val:
                return np.nan
        elif other <= val:
            return np.nan
    return val


def numba_pivotlow(arr, left, right, i):
    """Pivot low; NaN/None lengths → na (not ``int(nan)``)."""
    fl = pine_int(left)
    fr = pine_int(right)
    if fl != fl or fr != fr:
        return np.nan
    if not _is_f64_1d(arr):
        return np.nan
    return _numba_pivotlow_jit(arr, int(fl), int(fr), i)


def _ol_numba_pivotlow(arr, left, right, i):
    def impl(arr, left, right, i):
        return _numba_pivotlow_jit(arr, left, right, i)

    return impl


numba.extending.overload(numba_pivotlow)(_ol_numba_pivotlow)


@numba.njit(cache=True)
def numba_stoch(source, high, low, length, i):
    """Stochastic %K: (src - lowest(low)) / (highest(high) - lowest(low)) * 100.

    Full ``length`` window of finite high/low required (na poisons, like
    ``ta.highest`` / ``ta.lowest``). Nested ``ta.stoch(rsi, …)`` stays na
    until RSI itself is fully warmed.
    """
    length = int(length)
    if length <= 0 or i < length - 1:
        return np.nan
    hh = high[i]
    ll = low[i]
    if np.isnan(hh) or np.isnan(ll) or np.isnan(source[i]):
        return np.nan
    for j in range(1, length):
        h = high[i - j]
        l = low[i - j]
        if np.isnan(h) or np.isnan(l):
            return np.nan
        hh = max(hh, h)
        ll = min(ll, l)
    if hh == ll:
        return 50.0
    return 100.0 * (source[i] - ll) / (hh - ll)


@numba.njit(cache=True)
def numba_cci(arr, length, i):
    """CCI on a single source series (typical price or explicit source)."""
    length = int(length)
    if length <= 0 or i < length - 1:
        return np.nan
    mean = 0.0
    for j in range(length):
        v = arr[i - j]
        if np.isnan(v):
            return np.nan
        mean += v
    mean /= length
    md = 0.0
    for j in range(length):
        md += abs(arr[i - j] - mean)
    md /= length
    if md == 0.0:
        return 0.0
    return (arr[i] - mean) / (0.015 * md)


@numba.njit(cache=True)
def numba_vwap(src, vol, i):
    """Cumulative VWAP: sum(src*vol) / sum(vol) from bar 0..i."""
    cum_pv = 0.0
    cum_v = 0.0
    for j in range(i + 1):
        p = src[j]
        v = vol[j]
        if np.isnan(p) or np.isnan(v):
            continue
        cum_pv += p * v
        cum_v += v
    if cum_v == 0.0:
        return np.nan
    return cum_pv / cum_v


@numba.njit(cache=True)
def numba_sar(high, low, start, increment, maximum, i):
    """Parabolic SAR rebuilt from bar 0..i (reference Pine / TradingView).

    Bar 0 is na; bar 1 emits the seed (``low[0]``); from bar 2 on, Wilder's
    step with EP/AF updated before the reversal check, the reversal taken
    against the unclamped SAR (``sar = ep``), and the clamp to the previous
    two bars' extremes on non-reversal bars.
    """
    if i < 0 or len(high) == 0:
        return np.nan
    if i == 0:
        return np.nan
    sar = low[0]
    ep = high[0]
    af = start
    trend = 1  # 1 = long, -1 = short
    if i == 1:
        return sar
    for idx in range(2, i + 1):
        prev = sar
        sar = prev + af * (ep - prev)
        if trend == 1:
            if high[idx] > ep:
                ep = high[idx]
                af = af + increment
                af = min(af, maximum)
            if low[idx] < sar:
                trend = -1
                sar = ep
                ep = low[idx]
                af = start
            else:
                sar = min(sar, low[idx - 1], low[idx - 2])
        else:
            if low[idx] < ep:
                ep = low[idx]
                af = af + increment
                af = min(af, maximum)
            if high[idx] > sar:
                trend = 1
                sar = ep
                ep = high[idx]
                af = start
            else:
                sar = max(sar, high[idx - 1], high[idx - 2])
    return sar


@numba.njit(cache=True)
def numba_percentile_nearest_rank(arr, length, percentage, i):
    """Nearest-rank percentile over last ``length`` bars ending at ``i``."""
    length = int(length)
    if length <= 0 or i < length - 1:
        return np.nan
    # Copy window and insertion-sort (numba-friendly)
    window = np.empty(length, dtype=np.float64)
    count = 0
    for j in range(length):
        v = arr[i - j]
        if not np.isnan(v):
            window[count] = v
            count += 1
    if count == 0:
        return np.nan
    # insertion sort first count elements
    for a in range(1, count):
        key = window[a]
        b = a - 1
        while b >= 0 and window[b] > key:
            window[b + 1] = window[b]
            b -= 1
        window[b + 1] = key
    # Nearest rank: ceil(p/100 * n), 1-indexed
    rank = int((percentage / 100.0) * count + 0.999999)
    rank = max(rank, 1)
    rank = min(rank, count)
    return window[rank - 1]


@numba.njit(cache=True)
def numba_barssince(cond_arr, i):
    """Bars since ``cond_arr`` was last true (non-zero / non-nan)."""
    for j in range(i, -1, -1):
        c = cond_arr[j]
        if np.isnan(c) or c == 0.0:
            continue
        return float(i - j)
    return np.nan


@numba.njit(cache=True)
def numba_linreg(arr, length, offset, i):
    """Least-squares linear regression of ``arr`` over ``length``, value at offset.

    x runs 0..length-1 (oldest->newest). Result is the fitted value at
    ``x = length - 1 - offset`` (offset=0 -> current bar on the regression line).
    """
    length = int(length)
    offset = int(offset)
    if length < 2 or i < length - 1:
        return np.nan
    n = float(length)
    sum_x = 0.0
    sum_y = 0.0
    sum_xy = 0.0
    sum_xx = 0.0
    for j in range(length):
        x = float(j)
        y = arr[i - length + 1 + j]
        if np.isnan(y):
            return np.nan
        sum_x += x
        sum_y += y
        sum_xy += x * y
        sum_xx += x * x
    denom = n * sum_xx - sum_x * sum_x
    if denom == 0.0:
        return sum_y / n
    slope = (n * sum_xy - sum_x * sum_y) / denom
    intercept = (sum_y - slope * sum_x) / n
    return intercept + slope * (n - 1.0 - float(offset))


@numba.njit(cache=True)
def numba_vwma(src, vol, length, i):
    """Volume-weighted MA: sum(src*vol) / sum(vol) over last ``length`` bars."""
    length = int(length)
    if length <= 0 or i < length - 1:
        return np.nan
    sum_pv = 0.0
    sum_v = 0.0
    for j in range(length):
        p = src[i - j]
        v = vol[i - j]
        if np.isnan(p) or np.isnan(v):
            return np.nan
        sum_pv += p * v
        sum_v += v
    if sum_v == 0.0:
        return np.nan
    return sum_pv / sum_v


@numba.njit(cache=True)
def numba_mfi(high, low, close, vol, length, i):
    """Money Flow Index over ``length`` money-flow samples ending at ``i``.

    The first value lands at ``i == length - 1`` and ranks ``length - 1``
    directed samples; full ``length`` pairs follow from the next bar (verified
    against the TV golden export).
    """
    length = int(length)
    if length <= 0 or i < length - 1:
        return np.nan
    pairs = length if i >= length else length - 1
    pos = 0.0
    neg = 0.0
    for j in range(pairs):
        k = i - j
        tp = (high[k] + low[k] + close[k]) / 3.0
        tp_prev = (high[k - 1] + low[k - 1] + close[k - 1]) / 3.0
        if np.isnan(tp) or np.isnan(tp_prev) or np.isnan(vol[k]):
            return np.nan
        mf = tp * vol[k]
        if tp > tp_prev:
            pos += mf
        elif tp < tp_prev:
            neg += mf
        # tp == tp_prev -> neither (reference convention)
    if neg == 0.0:
        if pos == 0.0:
            return 50.0
        return 100.0
    ratio = pos / neg
    return 100.0 - (100.0 / (1.0 + ratio))


@numba.njit(cache=True)
def numba_rci(arr, length, i):
    """Rank Correlation Index (Spearman rho of time vs value ranks).

    Matches interpret ``ta.rci``: window oldest→newest, time ranks 0..n-1,
    value ranks via stable ascending sort (ties keep earlier index lower rank).
    Returns rho in ``[-1, 1]`` (not *100).
    """
    length = int(length)
    if length < 2 or i < length - 1:
        return np.nan
    n = length
    base = i - length + 1
    d2 = 0.0
    for a in range(n):
        va = arr[base + a]
        if np.isnan(va):
            return np.nan
        rank = 0
        for b in range(n):
            vb = arr[base + b]
            if np.isnan(vb):
                return np.nan
            # Stable order: lower value first; equal values keep lower index first
            if vb < va or (vb == va and b < a):
                rank += 1
        d = float(a - rank)
        d2 += d * d
    denom = float(n) * (float(n) * float(n) - 1.0)
    if denom == 0.0:
        return np.nan
    return 1.0 - (6.0 * d2) / denom


@numba.njit(cache=True)
def numba_rising(arr, length, i):
    """True if ``arr`` rose strictly for ``length`` consecutive bars."""
    length = int(length)
    if length <= 0 or i < length:
        return False
    for j in range(length):
        a = arr[i - j]
        b = arr[i - j - 1]
        if np.isnan(a) or np.isnan(b) or a <= b:
            return False
    return True


@numba.njit(cache=True)
def numba_falling(arr, length, i):
    """True if ``arr`` fell strictly for ``length`` consecutive bars."""
    length = int(length)
    if length <= 0 or i < length:
        return False
    for j in range(length):
        a = arr[i - j]
        b = arr[i - j - 1]
        if np.isnan(a) or np.isnan(b) or a >= b:
            return False
    return True


@numba.njit(cache=True)
def numba_highestbars(arr, length, i):
    """Offset to highest value in window (reference Pine / interpret parity).

    Returns ``0`` if the current bar is highest, ``-1`` if one bar ago, …,
    down to ``-(length-1)``. Short history (``i+1 < length``), invalid
    length, or all-NaN window → ``nan`` (reference Pine ``na``).

    On ties prefers the **newest** extreme in the window (rightmost; matches
    interpret ``_highestbars``).
    """
    length = int(length)
    if length <= 0 or i < 0:
        return np.nan
    if i + 1 < length:
        return np.nan
    start = i - length + 1
    best = np.nan
    best_idx = -1
    for k in range(start, i + 1):
        v = arr[k]
        if np.isnan(v):
            continue
        # >= → newest wins ties (reference Pine)
        if np.isnan(best) or v >= best:
            best = v
            best_idx = k
    if best_idx < 0:
        return np.nan
    return float(-(i - best_idx))


@numba.njit(cache=True)
def numba_lowestbars(arr, length, i):
    """Offset to lowest value in window (reference Pine / interpret parity).

    Same contract as :func:`numba_highestbars`: negative bars-back offset,
    ``nan`` when short / invalid / all-NaN; newest extreme on ties.
    """
    length = int(length)
    if length <= 0 or i < 0:
        return np.nan
    if i + 1 < length:
        return np.nan
    start = i - length + 1
    best = np.nan
    best_idx = -1
    for k in range(start, i + 1):
        v = arr[k]
        if np.isnan(v):
            continue
        if np.isnan(best) or v <= best:
            best = v
            best_idx = k
    if best_idx < 0:
        return np.nan
    return float(-(i - best_idx))


@numba.njit(cache=True)
def numba_percentrank(arr, length, i):
    """Percentrank matching interpret ``_percentrank``.

    Window is the previous ``length`` bars (``i-length .. i-1``); the current
    bar is excluded. Returns ``100 * count(v <= arr[i]) / length``. Warm-up
    (``i < length``), current nan, or any nan in the window → nan.
    """
    length = int(length)
    if length <= 0 or i < length:
        return np.nan
    v = arr[i]
    if np.isnan(v):
        return np.nan
    n_below = 0
    for j in range(1, length + 1):
        x = arr[i - j]
        if np.isnan(x):
            return np.nan
        if x <= v:
            n_below += 1
    return 100.0 * n_below / length


@numba.njit(cache=True)
def numba_obv(close, vol, i):
    """On-Balance Volume matching interpret ``_obv``.

    Returns 0 until 3 samples; accumulates from index 2 (skips
    ``close[0]`` vs ``close[1]``).
    """
    if i < 2:
        return 0.0
    obv = 0.0
    for j in range(2, i + 1):
        if close[j] > close[j - 1]:
            obv += vol[j]
        elif close[j] < close[j - 1]:
            obv -= vol[j]
    return obv


@numba.njit(cache=True)
def numba_ao(high, low, fast, slow, i):
    """Awesome Oscillator: SMA(hl2, fast) - SMA(hl2, slow). Default 5 / 34.

    Warm-up (``i < slow - 1``) is nan. Matches interpret ``_builtin_ta_ao``.
    """
    fast = int(fast)
    slow = int(slow)
    if fast <= 0 or slow <= 0 or i < slow - 1:
        return np.nan
    sf = 0.0
    ss = 0.0
    for j in range(slow):
        hl2 = 0.5 * (high[i - j] + low[i - j])
        if np.isnan(hl2):
            return np.nan
        if j < fast:
            sf += hl2
        ss += hl2
    return sf / fast - ss / slow


@numba.njit(cache=True)
def numba_aroon(high, low, length, i):
    """Aroon pair ``(down, up)`` matching interpret ``_builtin_ta_aroon``.

    Window is ``length + 1`` bars ending at ``i``. Ties keep the oldest
    extreme (Python ``max``/``min`` on range). Warm-up → (nan, nan).
    """
    length = int(length)
    window = length + 1
    if length <= 0 or i < length:
        return np.nan, np.nan
    hh = high[i - length]
    ll = low[i - length]
    hh_k = 0
    ll_k = 0
    for k in range(window):
        idx = i - length + k
        h = high[idx]
        lo = low[idx]
        if np.isnan(h) or np.isnan(lo):
            return np.nan, np.nan
        if h > hh:
            hh = h
            hh_k = k
        if lo < ll:
            ll = lo
            ll_k = k
    bars_since_hh = (window - 1) - hh_k
    bars_since_ll = (window - 1) - ll_k
    up = 100.0 * (length - bars_since_hh) / length
    down = 100.0 * (length - bars_since_ll) / length
    return down, up


@numba.njit(cache=True)
def numba_aroon_up_down(high, low, length, i):
    """TradingView/ta ``aroon`` tuple: ``(Aroon-Up, Aroon-Down)``.

    Built-in ``ta.aroon`` is ``(down, up)``; the published library swaps that
    order (see library docs: returns Aroon-Up then Aroon-Down).
    """
    down, up = numba_aroon(high, low, length, i)
    return up, down


@numba.njit(cache=True)
def numba_wma(arr, length, i):
    """Linear weighted MA: newest bar weight = length, oldest weight = 1."""
    length = int(length)
    if length <= 0 or i < length - 1:
        return np.nan
    weighted = 0.0
    total_w = 0.0
    for j in range(length):
        w = float(length - j)
        v = arr[i - j]
        if np.isnan(v):
            return np.nan
        weighted += v * w
        total_w += w
    if total_w == 0.0:
        return np.nan
    return weighted / total_w


@numba.njit(cache=True)
def numba_roc(arr, length, i):
    """Rate of Change: 100 * (arr[i] - arr[i-length]) / arr[i-length]."""
    length = int(length)
    if length <= 0 or i < length:
        return np.nan
    baseline = arr[i - length]
    if np.isnan(baseline) or baseline == 0.0 or np.isnan(arr[i]):
        return np.nan
    return 100.0 * (arr[i] - baseline) / baseline


@numba.njit(cache=True)
def numba_sum(arr, period, i):
    """Rolling sum of last ``period`` bars ending at ``i``."""
    period = int(period)
    if period <= 0 or i < period - 1:
        return np.nan
    s = 0.0
    for j in range(period):
        v = arr[i - j]
        if np.isnan(v):
            return np.nan
        s += v
    return s


@numba.njit(cache=True)
def numba_variance(arr, period, i):
    """Population variance (n) over last ``period`` bars — ``stdev**2``."""
    period = int(period)
    if period <= 1 or i < period - 1:
        return np.nan
    mean = 0.0
    for j in range(period):
        v = arr[i - j]
        if np.isnan(v):
            return np.nan
        mean += v
    mean /= period
    var = 0.0
    for j in range(period):
        d = arr[i - j] - mean
        var += d * d
    return var / period


@numba.njit(cache=True)
def numba_dev(arr, period, i):
    """Mean absolute deviation from SMA over last ``period`` bars."""
    period = int(period)
    if period <= 0 or i < period - 1:
        return np.nan
    mean = 0.0
    for j in range(period):
        v = arr[i - j]
        if np.isnan(v):
            return np.nan
        mean += v
    mean /= period
    md = 0.0
    for j in range(period):
        md += abs(arr[i - j] - mean)
    return md / period


@numba.njit(cache=True)
def numba_correlation(a, b, period, i):
    """Pearson correlation of series ``a`` and ``b`` over last ``period`` bars."""
    period = int(period)
    if period < 2 or i < period - 1:
        return np.nan
    mean_a = 0.0
    mean_b = 0.0
    for j in range(period):
        va = a[i - j]
        vb = b[i - j]
        if np.isnan(va) or np.isnan(vb):
            return np.nan
        mean_a += va
        mean_b += vb
    mean_a /= period
    mean_b /= period
    num = 0.0
    den_a = 0.0
    den_b = 0.0
    for j in range(period):
        da = a[i - j] - mean_a
        db = b[i - j] - mean_b
        num += da * db
        den_a += da * da
        den_b += db * db
    if den_a == 0.0 or den_b == 0.0:
        return np.nan
    return num / np.sqrt(den_a * den_b)


@numba.njit(cache=True)
def numba_alma(arr, length, offset, sigma, i):
    """Arnaud Legoux Moving Average over last ``length`` bars ending at ``i``.

    Weights: Gaussian centered at ``m = offset * (length - 1)`` with
    ``s = length / sigma`` (reference defaults offset=0.85, sigma=6).
    Index 0 in the weight loop is the oldest bar in the window.
    """
    length = int(length)
    if length <= 0 or i < length - 1:
        return np.nan
    if sigma == 0.0:
        return np.nan
    m = offset * (length - 1)
    s = length / sigma
    s2 = 2.0 * s * s
    wsum = 0.0
    total = 0.0
    for k in range(length):
        # k=0 oldest … k=length-1 newest
        v = arr[i - length + 1 + k]
        if np.isnan(v):
            return np.nan
        d = float(k) - m
        w = np.exp(-(d * d) / s2)
        total += v * w
        wsum += w
    if wsum == 0.0:
        return np.nan
    return total / wsum


@numba.njit(cache=True)
def _numba_wma_at(arr, end_idx, period):
    """WMA ending at ``end_idx`` with length ``period`` (newest weight = period)."""
    period = int(period)
    if period <= 0 or end_idx < period - 1:
        return np.nan
    weighted = 0.0
    total_w = 0.0
    for j in range(period):
        w = float(period - j)
        v = arr[end_idx - j]
        if np.isnan(v):
            return np.nan
        weighted += v * w
        total_w += w
    if total_w == 0.0:
        return np.nan
    return weighted / total_w


@numba.njit(cache=True)
def numba_hma(arr, length, i):
    """Hull Moving Average: WMA(2*WMA(n/2) - WMA(n), sqrt(n)) at bar ``i``."""
    length = int(length)
    if length <= 0 or i < length - 1:
        return np.nan
    half = length // 2
    half = max(half, 1)
    sqrt_n = int(np.sqrt(float(length)))
    sqrt_n = max(sqrt_n, 1)
    # Full WMA needs ``length`` bars at each of last sqrt_n ends
    if i < length + sqrt_n - 2:
        return np.nan

    diffs = np.empty(sqrt_n, dtype=np.float64)
    for t in range(sqrt_n):
        end = i - t
        wh = _numba_wma_at(arr, end, half)
        wf = _numba_wma_at(arr, end, length)
        if np.isnan(wh) or np.isnan(wf):
            return np.nan
        diffs[t] = 2.0 * wh - wf
    weighted = 0.0
    total_w = 0.0
    for j in range(sqrt_n):
        w = float(sqrt_n - j)
        weighted += diffs[j] * w
        total_w += w
    if total_w == 0.0:
        return np.nan
    return weighted / total_w


@numba.njit(cache=True)
def _wma_window_sums(arr, end_idx, period):
    """Return (sum, weighted_sum) for WMA window ending at ``end_idx``, or (nan,nan)."""
    period = int(period)
    s = 0.0
    ws = 0.0
    start = end_idx - period + 1
    for k in range(period):
        v = arr[start + k]
        if np.isnan(v):
            return np.nan, np.nan
        s += v
        ws += v * (k + 1)
    return s, ws


@numba.njit(cache=True)
def numba_hma_inc(arr, length, i, st, raw):
    """Amortized-O(1) HMA via multi-stage incremental WMA.

    ``st``: [half_s, half_ws, full_s, full_ws, outer_s, outer_ws, last_i]
    ``raw``: intermediate series buffer (same length as ``arr``); filled with
    ``2*WMA(half) - WMA(full)`` for each bar as we advance.

    Half/full/outer sliding sums reseed from the window every ``length`` bars to
    bound float drift (parity vs ``numba_hma`` ≤ 1e-10). Catch-up / rewind safe.
    """
    length = int(length)
    if length <= 0 or i < 0:
        return np.nan
    half = length // 2
    half = max(half, 1)
    sqrt_n = int(np.sqrt(float(length)))
    sqrt_n = max(sqrt_n, 1)
    half_tw = half * (half + 1) / 2.0
    full_tw = length * (length + 1) / 2.0
    outer_tw = sqrt_n * (sqrt_n + 1) / 2.0
    need = length + sqrt_n - 2
    # Reseed cadence: at least every `length` bars (amortized O(1))
    reseed_every = length if length > 0 else 1

    if np.isnan(st[6]):
        last = -1
    else:
        last = int(st[6])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
        st[2] = np.nan
        st[3] = np.nan
        st[4] = np.nan
        st[5] = np.nan

    hs = st[0]
    hws = st[1]
    fs = st[2]
    fws = st[3]
    os_ = st[4]
    ows = st[5]

    for j in range(last + 1, i + 1):
        # --- half WMA ---
        if j < half - 1:
            hs = np.nan
            hws = np.nan
        elif j == half - 1 or np.isnan(hs) or (j % reseed_every == 0):
            hs, hws = _wma_window_sums(arr, j, half)
        else:
            old = arr[j - half]
            new = arr[j]
            if np.isnan(old) or np.isnan(new):
                hs = np.nan
                hws = np.nan
            else:
                hws = hws - hs + new * half
                hs = hs - old + new

        # --- full WMA ---
        if j < length - 1:
            fs = np.nan
            fws = np.nan
        elif j == length - 1 or np.isnan(fs) or (j % reseed_every == 0):
            fs, fws = _wma_window_sums(arr, j, length)
        else:
            old = arr[j - length]
            new = arr[j]
            if np.isnan(old) or np.isnan(new):
                fs = np.nan
                fws = np.nan
            else:
                fws = fws - fs + new * length
                fs = fs - old + new

        # intermediate raw = 2*half - full (both must be valid)
        if np.isnan(hws) or np.isnan(fws) or j < length - 1:
            raw[j] = np.nan
        else:
            raw[j] = 2.0 * (hws / half_tw) - (fws / full_tw)

        # --- outer WMA of raw over sqrt_n ---
        if j < need:
            os_ = np.nan
            ows = np.nan
        elif j == need or np.isnan(os_) or (j % reseed_every == 0):
            os_, ows = _wma_window_sums(raw, j, sqrt_n)
        else:
            old = raw[j - sqrt_n]
            new = raw[j]
            if np.isnan(old) or np.isnan(new):
                os_ = np.nan
                ows = np.nan
            else:
                ows = ows - os_ + new * sqrt_n
                os_ = os_ - old + new

    st[0] = hs
    st[1] = hws
    st[2] = fs
    st[3] = fws
    st[4] = os_
    st[5] = ows
    st[6] = float(i)
    if i < need or np.isnan(ows):
        return np.nan
    return ows / outer_tw


@numba.njit(cache=True)
def numba_tsi(arr, short_len, long_len, i):
    """True Strength Index: double-smoothed momentum / double-smoothed |mom|.

    Reference Pine: ``ta.tsi(source, short_length, long_length)`` —
    ``EMA(EMA(mom, long), short) / EMA(EMA(|mom|, long), short)`` (ratio in
    ``[-1, 1]``). EMAs use SMA seed (same as ``numba_ema``).
    """
    short_len = int(short_len)
    long_len = int(long_len)
    if short_len <= 0 or long_len <= 0:
        return np.nan
    need = long_len + short_len - 1
    if i < need:
        return np.nan

    alpha_l = 2.0 / (long_len + 1.0)
    alpha_s = 2.0 / (short_len + 1.0)

    sum_m = 0.0
    sum_a = 0.0
    for j in range(1, long_len + 1):
        mom = arr[j] - arr[j - 1]
        sum_m += mom
        sum_a += abs(mom)
    ema_m = sum_m / long_len
    ema_a = sum_a / long_len

    seed_sm = ema_m
    seed_sa = ema_a
    seed_count = 1
    short_m = 0.0
    short_a = 0.0
    short_ready = False

    for j in range(long_len + 1, i + 1):
        mom = arr[j] - arr[j - 1]
        ema_m = alpha_l * mom + (1.0 - alpha_l) * ema_m
        ema_a = alpha_l * abs(mom) + (1.0 - alpha_l) * ema_a
        if not short_ready:
            seed_sm += ema_m
            seed_sa += ema_a
            seed_count += 1
            if seed_count == short_len:
                short_m = seed_sm / short_len
                short_a = seed_sa / short_len
                short_ready = True
        else:
            short_m = alpha_s * ema_m + (1.0 - alpha_s) * short_m
            short_a = alpha_s * ema_a + (1.0 - alpha_s) * short_a

    if not short_ready:
        return np.nan
    if short_a == 0.0:
        return 0.0
    return short_m / short_a


# ---------------------------------------------------------------------------
# Object-mode coercion helpers (pure Python; never called under njit)
# ---------------------------------------------------------------------------


def pine_add(a, b):
    """Pine ``+``: numeric add, or string concat when either side is text."""
    if isinstance(a, str) or isinstance(b, str):
        return str(a) + str(b)
    try:
        return a + b
    except TypeError:
        return str(a) + str(b)


def safe_float(x):
    """Best-effort float cast for plot/series stores in object mode.

    UDT dicts, hline/label/table handles, callables, version strings, ndarrays,
    and sequences must not raise — return NaN (or first element when useful).
    """
    try:
        if x is None:
            return np.nan
        # bool and numpy.bool_ (not a subclass of bool on recent NumPy)
        if isinstance(x, (bool, np.bool_)):
            return 1.0 if x else 0.0
        if isinstance(x, (int, float, np.integer, np.floating)):
            return float(x)
        # Drawing / UDT / map handles
        if isinstance(x, (dict, set)):
            return np.nan
        # Full series buffers or multi-d arrays must not hit bare float()
        if isinstance(x, np.ndarray):
            if x.size == 0:
                return np.nan
            return safe_float(x.reshape(-1)[0])
        if isinstance(x, (list, tuple)):
            if len(x) == 0:
                return np.nan
            # "setting an array element with a sequence" — take first element
            return safe_float(x[0])
        if callable(x) and not isinstance(x, type):
            return np.nan
        if isinstance(x, str):
            # version strings / colors / labels / size enums are not floats
            s = x.strip()
            if not s or s.startswith("#"):
                return np.nan
            # Reject pure words (Round, Neutral, small, tiny, …)
            if any(c.isalpha() for c in s) and not any(c.isdigit() for c in s):
                return np.nan
            if s.count(".") > 1 or not (s[0].isdigit() or s[0] in "+-" or s[0] == "."):
                return np.nan
            return float(s)
        # array-like with shape (e.g. some matrix stubs)
        shape = getattr(x, "shape", None)
        if shape is not None:
            try:
                flat = np.asarray(x).reshape(-1)
                if flat.size == 0:
                    return np.nan
                return safe_float(flat[0])
            except Exception:
                return np.nan
        return float(x)
    except Exception:
        return np.nan


def na_num(x):
    """Fast None→nan coercion for object-mode arithmetic / comparisons.

    Hot path: ``None`` → ``nan``; bare ``float``/``int`` identity (no alloc).
    Everything else falls through to :func:`safe_float` (handles bool, str,
    UDT dicts, sequences, …). Never raises — used in generated bar loops.
    """
    if x is None:
        return np.nan
    # CPython exact types (Pine scalars are usually these)
    t = type(x)
    if t is float or t is int:
        return x
    if t is bool:
        return 1.0 if x else 0.0
    if t is np.float64 or t is np.int64:
        return float(x)
    return safe_float(x)


def safe_int(x):
    """Best-effort int cast; NaN/invalid → 0 (Pine-ish fallback)."""
    try:
        f = safe_float(x)
        if f != f:  # NaN
            return 0
        return int(f)
    except Exception:
        return 0


@numba.njit(cache=True)
def _pine_int_jit(x):
    """nopython Pine ``int()``: NaN/inf → nan; finite truncate toward zero."""
    if x != x or not np.isfinite(x):
        return np.nan
    return float(int(x))


def pine_int(x):
    """Pine ``int()``: None/NaN/inf → nan; finite floats truncate toward zero.

    Distinct from :func:`safe_int`, which maps NaN → 0 for lengths / indexes.
    Python ``int(nan)`` raises ``ValueError``; Pine ``int(na)`` is ``na``.
    """
    fv = x if _is_plain_float(x) else safe_float(x)
    return _pine_int_jit(fv)


_register_njit_overload(pine_int, _pine_int_jit)


@numba.njit(cache=True)
def _pine_bool_jit(x):
    """nopython Pine ``bool()``: NaN → False; else nonzero."""
    if x != x:
        return False
    return x != 0.0


def pine_bool(x):
    """Pine ``bool()``: None/NaN → False (Python ``bool(nan)`` is True)."""
    if x is None:
        return False
    if isinstance(x, str):
        return bool(x)
    fv = x if _is_plain_float(x) else safe_float(x)
    return _pine_bool_jit(fv)


_register_njit_overload(pine_bool, _pine_bool_jit)


@numba.njit(cache=True)
def _pine_not_jit(x):
    """nopython Pine ``not``: NaN stays NaN; otherwise 0.0 / 1.0."""
    if x != x:
        return np.nan
    return 0.0 if x != 0.0 else 1.0


def pine_not(x):
    """Pine ``not``: ``na`` propagates; otherwise ``0.0`` / ``1.0``.

    Python ``not np.nan`` is ``False`` because NaN is truthy. Pine ``not na``
    is ``na``. The numeric result is what plots and ``na()`` already expect
    (``1`` / ``0`` / ``na``), and :func:`pine_bool` treats the NaN as false
    when the value is used as a condition.
    """
    if x is None:
        return np.nan
    if isinstance(x, (bool, np.bool_)):
        return 0.0 if x else 1.0
    if isinstance(x, str):
        return 0.0 if x else 1.0
    fv = x if _is_plain_float(x) else safe_float(x)
    return _pine_not_jit(fv)


_register_njit_overload(pine_not, _pine_not_jit)


def pine_string(x):
    """Pine ``string()``: None/NaN → ``na``; bools ``true``/``false``."""
    if x is None:
        return "na"
    if isinstance(x, bool):
        return "true" if x else "false"
    if isinstance(x, (float, np.floating)) and x != x:
        return "na"
    return str(x)


def safe_period(x, default: int = 0) -> int:
    """Coerce a TA length / for-loop bound to a plain int.

    Handles float NaN (``int(nan)`` raises), multi-d ndarrays
    (``only 0-dimensional arrays…``), None, and non-numeric junk.
    Returns *default* (0) on failure so callers can treat ``period <= 0``
    as “not ready” without crashing the bar loop.
    """
    try:
        f = safe_float(x)
        if f != f:  # NaN
            return int(default)
        return int(f)
    except Exception:
        return int(default)


def safe_len(x) -> int:
    """Pine-friendly length: arrays/lists/strings ok; scalar → 0 (not TypeError)."""
    if x is None:
        return 0
    if isinstance(x, (list, tuple, str, dict, set)):
        return len(x)
    if isinstance(x, np.ndarray):
        return int(x.size) if x.ndim == 0 else int(x.shape[0])
    # float/int series values are not collections
    return 0


def safe_iter(x):
    """Iterate only real collections; scalars/NaN → empty (no TypeError)."""
    if x is None:
        return ()
    if isinstance(x, (list, tuple, str, dict, set)):
        return x
    if isinstance(x, np.ndarray):
        if x.ndim == 0:
            return ()
        return x
    if isinstance(x, (float, int, bool, complex, np.floating, np.integer)):
        return ()
    try:
        iter(x)
        return x
    except TypeError:
        return ()


def safe_iter_pairs(x):
    """Iterate ``(key, value)`` / ``(index, value)`` pairs; non-iterable → empty.

    dict → ``.items()``; list/tuple of 2-seqs as-is; other sequences →
    ``enumerate``; scalars / str / None → empty. Does not change ``safe_iter``.
    """
    if x is None:
        return ()
    if isinstance(x, dict):
        return x.items()
    if isinstance(x, (list, tuple)):
        if x and all(isinstance(e, (list, tuple)) and len(e) == 2 for e in x):
            return x
        return enumerate(x)
    if isinstance(x, np.ndarray):
        if x.ndim == 0:
            return ()
        if x.ndim == 2 and x.shape[1] == 2:
            return x
        return enumerate(x)
    if isinstance(x, (str, bytes, float, int, bool, complex, np.floating, np.integer, np.bool_)):
        return ()
    items = getattr(x, "items", None)
    if callable(items):
        try:
            return items()
        except Exception:
            return ()
    try:
        iter(x)
        return enumerate(x)
    except TypeError:
        return ()


def safe_sum(x):
    """Sum numeric elements of a collection; skip str/dict/None (no TypeError)."""
    if x is None:
        return 0.0
    if isinstance(x, (float, int, np.floating, np.integer, bool)):
        f = safe_float(x)
        return 0.0 if f != f else f
    total = 0.0
    n = 0
    try:
        items = safe_iter(x)
    except Exception:
        return 0.0
    for e in items:
        if isinstance(e, (list, tuple, np.ndarray)):
            total += safe_sum(e)
            n += 1
            continue
        f = safe_float(e)
        if f == f:  # not NaN
            total += f
            n += 1
    return total


def array_copy_value(x):
    """``array.copy`` — shallow copy of a list/tuple/ndarray, else ``[]``.

    Keeps the None/na case total: Pine's ``array.copy(na)`` yields an empty
    array rather than raising, matching the runtime's NA-as-empty semantics.
    """
    if isinstance(x, (list, tuple, np.ndarray)):
        return list(x)
    return []


def safe_max(x):
    """Max of numeric elements; empty / non-numeric → NaN."""
    if x is None:
        return np.nan
    if isinstance(x, (float, int, np.floating, np.integer, bool)):
        return safe_float(x)
    best = np.nan
    for e in safe_iter(x):
        if isinstance(e, (list, tuple, np.ndarray)):
            # matrix row/col: use first numeric leaf or flatten
            f = safe_max(e)
        else:
            f = safe_float(e)
        if f != f:
            continue
        if best != best or f > best:
            best = f
    return best


def safe_min(x):
    """Min of numeric elements; empty / non-numeric → NaN."""
    if x is None:
        return np.nan
    if isinstance(x, (float, int, np.floating, np.integer, bool)):
        return safe_float(x)
    best = np.nan
    for e in safe_iter(x):
        if isinstance(e, (list, tuple, np.ndarray)):
            f = safe_min(e)
        else:
            f = safe_float(e)
        if f != f:
            continue
        if best != best or f < best:
            best = f
    return best


def udt_get_field(obj, key, default=np.nan):
    """Read ``obj[key]`` when *obj* is a UDT dict; else *default*.

    Evaluates *obj* once (call arg), so it is safe in list-comprehension
    iterables where a walrus bind is a SyntaxError.
    """
    if isinstance(obj, dict):
        return obj.get(key, default)
    return default


def udt_index(obj, idx):
    """Index a Pine UDT dict or list/array.

    Dict fields stay non-negative. List, tuple, and ndarray use v6
    negative-from-end (``array.get``). ``na`` / NaN is ``na``, not element 0.
    Other non-numeric indexes still fall back to 0.
    """
    if idx is None:
        return np.nan
    if isinstance(idx, (float, np.floating)) and idx != idx:
        return np.nan
    try:
        i = int(idx)
    except (TypeError, ValueError):
        i = 0
    if isinstance(obj, dict):
        vals = list(obj.values())
        if 0 <= i < len(vals):
            return vals[i]
        return np.nan
    if isinstance(obj, (list, tuple)):
        n = len(obj)
        if i < 0:
            i += n
        if 0 <= i < n:
            return obj[i]
        return np.nan
    if isinstance(obj, np.ndarray) and obj.ndim >= 1:
        n = len(obj)
        if i < 0:
            i += n
        if 0 <= i < n:
            return obj[i]
        return np.nan
    return np.nan


def udt_set_field(obj, key, val):
    """Assign ``obj[key] = val`` when *obj* is a UDT dict; no-op for na/scalars.

    Nested field writes like ``this.__timer.offset := x`` emit
    ``udt_set_field(this['__timer'], 'offset', x)``. When ``__timer`` is still
    ``na`` (``np.nan``), a raw ``nan['offset'] = x`` would raise
    ``'float' object does not support item assignment`` (motion library).
    """
    if isinstance(obj, dict):
        obj[key] = val
    return val


@numba.njit(cache=True)
def numba_timeframe_change(time_arr, i, bucket_ms):
    """True when bar ``i`` opens a new fixed-width UTC bucket.

    ``bucket_ms`` is the timeframe width in milliseconds. Seconds-scale
    timestamps (< 1e11) are scaled to ms. Bar 0 is a new period.
    NaN current is False; NaN prev after bar 0 is False.
    """
    if bucket_ms <= 0.0:
        return False
    if i < 0:
        return False
    t0 = time_arr[i]
    if t0 != t0:
        return False
    if i <= 0:
        return True
    t1 = time_arr[i - 1]
    if t1 != t1:
        return False
    if t0 < 1.0e11:
        t0 = t0 * 1000.0
    if t1 < 1.0e11:
        t1 = t1 * 1000.0
    return (t0 // bucket_ms) != (t1 // bucket_ms)


def timeframe_change_at(time_arr, i, timeframe_str, tz=None):
    """Object-mode ``timeframe.change`` for a (possibly dynamic) TF string."""
    from pynescript.ast.evaluator.builtins.timeframe import timeframe_period_changed

    try:
        idx = int(i)
    except (TypeError, ValueError):
        return False
    if idx < 0:
        return False
    try:
        n = len(time_arr)
    except TypeError:
        return False
    if idx >= n:
        return False
    curr = time_arr[idx]
    prev = time_arr[idx - 1] if idx > 0 else None
    zone = tz if tz is not None else chart_timezone()
    return timeframe_period_changed(curr, prev, timeframe_str, bar_index=idx, tz=zone)


def pine_time_shift(arr, idx, bars_back):
    """Chart ``bars_back`` shift with clamping (positive = past).

    Offsets past the oldest sample clamp to the oldest; a negative (forward)
    chart shift clamps to the current bar because the chart series has no
    future samples. ``na`` / non-finite counts are ignored (current bar),
    matching interpret.
    """
    try:
        n = int(bars_back)
    except (TypeError, ValueError, OverflowError):
        n = 0
    # A forward chart-bar shift has no future samples; match interpret's
    # clamp to the current bar rather than reading ahead.
    n = max(n, 0)
    j = int(idx) - n
    j = max(j, 0)
    last = len(arr) - 1
    j = min(j, last)
    return arr[j]


def pine_time_call(
    bar_open,
    timeframe,
    tf_supplied,
    session,
    timezone,
    timeframe_bars_back,
    close,
    chart_close,
    extra=None,
):
    """Object-mode ``time()`` / ``time_close()`` — same resolver as interpret."""
    from pynescript.ast.evaluator.builtins.timeframe import _eval_time_call

    func = "time_close" if close else "time"
    if not _CHART_TF_FLAGS:
        set_chart_timeframe()
    return _eval_time_call(
        func=func,
        bar_open=bar_open,
        timeframe=timeframe,
        timeframe_supplied=bool(tf_supplied),
        session=session,
        timezone=timezone,
        timeframe_bars_back=timeframe_bars_back,
        close=bool(close),
        chart_close=chart_close,
        chart_period=str(chart_timeframe("period")),
        extra=None if extra is None else str(extra),
    )


def pine_raise(*parts) -> None:
    """Expression-safe ``runtime.error`` for generated code.

    Pine ``runtime.error(...)`` appears in statement and expression contexts
    (ternary/switch arms, ``return runtime.error(...)``). Python ``raise`` is
    only a statement, so emitted code calls this helper instead.

    One argument is stringified as-is. Extra arguments use interpret's
    ``format_log_message`` so ``runtime.error("a", "b")`` raises ``a b``
    (and ``"a={0}", 7`` raises ``a=7``) instead of the first argument alone.
    A single compile-time literal stays on :func:`pine_raise_njit`.

    Named without a leading underscore so ``from numba_builtins import *``
    (used by compiled prologs) exports it.
    """
    if len(parts) > 1:
        # Same formatter as the interpreter. Lazy import: this module is
        # star-imported by numeric njit modules that never call it.
        from pynescript.ast.evaluator.builtins.logging import format_log_message

        raise RuntimeError(format_log_message(*parts))
    msg = parts[0] if parts else ""
    raise RuntimeError(str(msg))


@numba.njit(cache=False)
def pine_raise_njit(msg) -> None:
    """njit-safe ``runtime.error`` raise for numeric compile mode.

    Used only for compile-time literal messages; Numba supports raising with
    a Unicode argument. Object-mode/dynamic messages keep :func:`pine_raise`.
    """
    raise RuntimeError(str(msg))


# Host chart identity for compile-mode ``syminfo.ticker`` / ``tickerid`` / ``prefix``.
# Runtime sets these before ``CompiledScript.run`` so error strings and ticker
# concatenation match interpret (``:PARITY`` vs hardcoded ``SYMBOL``).
_CHART_TICKER = "SYMBOL"
_CHART_TICKERID = "SYMBOL"
_CHART_PREFIX = ""
_CHART_TIMEZONE = "UTC"


def set_chart_identity(ticker="SYMBOL", tickerid=None, prefix="", timezone="UTC"):
    """Install chart ticker identity for the next compiled run (object mode)."""
    global _CHART_TICKER, _CHART_TICKERID, _CHART_PREFIX, _CHART_TIMEZONE
    t = "SYMBOL" if ticker is None else str(ticker)
    _CHART_TICKER = t
    _CHART_TICKERID = t if tickerid is None else str(tickerid)
    _CHART_PREFIX = "" if prefix is None else str(prefix)
    z = "UTC" if timezone is None else str(timezone).strip()
    _CHART_TIMEZONE = z or "UTC"


def chart_ticker():
    """Pine ``syminfo.ticker`` (bare ticker)."""
    return _CHART_TICKER


def chart_tickerid():
    """Pine ``syminfo.tickerid`` (prefix:ticker or bare)."""
    return _CHART_TICKERID


def chart_prefix():
    """Pine ``syminfo.prefix`` (exchange / empty)."""
    return _CHART_PREFIX


def chart_timezone():
    """Pine ``syminfo.timezone`` (IANA name; UTC default)."""
    return _CHART_TIMEZONE


# Host chart timeframe for compile-mode ``timeframe.*``. Read at run time, so
# the generated code (and its source-keyed caches) stays timeframe-agnostic.
_CHART_TF_FLAGS: dict = {}


def set_chart_timeframe(period=None):
    """Install the chart timeframe for the next compiled run; ``None`` is a daily chart."""
    global _CHART_TF_FLAGS
    from pynescript.ast.evaluator.builtins.timeframe import _period_flags

    p = "" if period is None else str(period).strip()
    _CHART_TF_FLAGS = _period_flags(p or "1D")


def chart_timeframe(attr):
    """Pine ``timeframe.<attr>`` of the chart (``period``, ``multiplier``, ``isdaily``, …)."""
    if not _CHART_TF_FLAGS:
        set_chart_timeframe()
    return _CHART_TF_FLAGS[attr]


def chart_timeframe_in_seconds(timeframe_str=None):
    """Pine ``timeframe.in_seconds(tf)``; *tf* defaults to the chart period."""
    from pynescript.ast.evaluator.builtins.timeframe import timeframe_in_seconds

    tf = "" if timeframe_str is None else str(timeframe_str).strip()
    return float(timeframe_in_seconds(tf or chart_timeframe("period")))


def chart_timeframe_from_seconds(seconds):
    """Pine ``timeframe.from_seconds(seconds)`` (same helper as interpret)."""
    from pynescript.ast.evaluator.builtins.timeframe import timeframe_from_seconds

    return timeframe_from_seconds(int(seconds))


def compile_security_htf_value(
    kind,
    field,
    offset,
    ta_name,
    ta_length,
    timeframe,
    bar_idx,
    open_arr,
    high_arr,
    low_arr,
    close_arr,
    vol_arr,
    time_arr,
    gaps_on=False,
    lookahead_on=False,
    timezone="UTC",
    data_feed=None,
    data_provider=None,
):
    """Object-mode per-bar HTF ``request.security`` (interpret resample helpers)."""
    from pynescript.ast.evaluator.builtins.request import compile_htf_security_value

    return compile_htf_security_value(
        kind,
        field,
        offset,
        ta_name,
        ta_length,
        timeframe,
        bar_idx,
        open_arr,
        high_arr,
        low_arr,
        close_arr,
        vol_arr,
        time_arr,
        gaps_on=gaps_on,
        lookahead_on=lookahead_on,
        timezone=timezone,
        data_feed=data_feed,
        data_provider=data_provider,
        symbol=chart_tickerid() or chart_ticker(),
    )


_RGBA_RE = re.compile(
    r"^rgba?\(\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*,"
    r"\s*([+-]?\d+(?:\.\d+)?)"
    r"(?:\s*,\s*([+-]?\d+(?:\.\d+)?))?\s*\)$",
    re.IGNORECASE,
)
_STR_FORMAT_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")


def _parse_color_rgba(base):
    """Return ``(r, g, b, a_0_255)`` or None from a compile color payload."""
    if base is None:
        return None
    if isinstance(base, (float, np.floating)) and base != base:
        return None
    if isinstance(base, str):
        s = base.strip()
        if not s:
            return None
        m = _RGBA_RE.match(s)
        if m is not None:
            r = int(float(m.group(1)))
            g = int(float(m.group(2)))
            b = int(float(m.group(3)))
            if m.group(4) is None:
                a = 255
            else:
                af = float(m.group(4))
                a = int(af) if af > 1.0 else round(af * 255.0)
            return (max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b)), max(0, min(255, a)))
        if s[0] == "#":
            h = s[1:]
        else:
            h = s
        if len(h) == 6:
            try:
                r = int(h[0:2], 16)
                g = int(h[2:4], 16)
                b = int(h[4:6], 16)
            except ValueError:
                return None
            return (r, g, b, 255)
        if len(h) == 8:
            try:
                r = int(h[0:2], 16)
                g = int(h[2:4], 16)
                b = int(h[4:6], 16)
                a = int(h[6:8], 16)
            except ValueError:
                return None
            return (r, g, b, a)
        return None
    to_rgba = getattr(base, "to_rgba", None)
    if callable(to_rgba):
        try:
            return _parse_color_rgba(str(to_rgba()))
        except Exception:
            return None
    return None


def pine_color_new(base, transp=None):
    """Pine ``color.new(base, transp)`` → interpret-style ``rgba(r, g, b, a)``.

    ``transp`` is 0-100 (100 = fully transparent). Alpha uses the interpret
    contract ``int(255 * (1 - transp/100))`` so bgcolor series match.
    """
    parsed = _parse_color_rgba(base)
    if parsed is None:
        return None if base is None else base
    r, g, b, a = parsed
    if transp is None:
        return (
            f"rgba({r}, {g}, {b}, {a / 255.0})"
            if a != 255
            else (base if isinstance(base, str) else f"#{r:02X}{g:02X}{b:02X}")
        )
    try:
        if isinstance(transp, (float, np.floating)) and transp != transp:
            return f"rgba({r}, {g}, {b}, {a / 255.0})"
        tv = int(transp)
    except (TypeError, ValueError):
        return base if isinstance(base, str) else f"#{r:02X}{g:02X}{b:02X}"
    tv = max(0, min(100, tv))
    a = int(255 * (1.0 - tv / 100.0))
    return f"rgba({r}, {g}, {b}, {a / 255.0})"


def pine_str_format(fmt, *args):
    """Pine ``str.format(fmt, ...)`` MessageFormat-ish ``{0}`` placeholders."""
    if fmt is None:
        return "NaN"
    if isinstance(fmt, (float, np.floating)) and fmt != fmt:
        return "NaN"
    value = str(fmt)
    fmt_args = list(args)

    def _replace(match: re.Match) -> str:
        body = match.group(1)
        parts = [p.strip() for p in body.split(",")]
        try:
            idx = int(parts[0])
        except (TypeError, ValueError):
            return match.group(0)
        if idx < 0 or idx >= len(fmt_args):
            return ""
        arg = fmt_args[idx]
        if arg is None:
            return "NaN"
        if isinstance(arg, (float, np.floating)) and arg != arg:
            return "NaN"
        kind = parts[1].lower() if len(parts) > 1 else ""
        pattern = parts[2] if len(parts) > 2 else ""
        if kind in {"", "string"}:
            return str(arg)
        if kind == "number":
            try:
                num = float(arg)
            except (TypeError, ValueError):
                return str(arg)
            if pattern:
                if "." in pattern:
                    decimals = len(pattern.split(".", 1)[1])
                    return f"{num:.{decimals}f}"
                try:
                    return str(int(num))
                except (TypeError, ValueError):
                    return f"{num:g}"
            return f"{num:g}"
        if kind == "integer":
            try:
                return str(int(float(arg)))
            except (TypeError, ValueError):
                return str(arg)
        return str(arg)

    try:
        return _STR_FORMAT_PLACEHOLDER_RE.sub(_replace, value)
    except Exception:
        try:
            return value.format(*fmt_args)
        except Exception:
            return value + "".join(str(a) for a in fmt_args)


def safe_contains(container, value) -> bool:
    """Pine ``array.includes`` / ``x in y`` that never TypeErrors on scalars."""
    if container is None:
        return False
    if isinstance(container, (float, int, bool, complex, np.floating, np.integer, np.bool_)):
        return False
    try:
        return value in container
    except TypeError:
        return False


def str_split(value, sep=None):
    """Pine ``str.split(source, separator?)``.

    Python forbids ``str.split("")`` (empty separator). Pine uses empty
    separator to mean "split into characters" — return ``list(s)``.
    """
    s = "" if value is None else str(value)
    if sep is None:
        return s.split()
    sep_s = str(sep)
    if sep_s == "":
        return list(s)
    return s.split(sep_s)


def store_src_py(dst, val, i):
    """Object-mode series materialize: coerce non-numeric (list/str/…) to NaN.

    Avoids ``list + 0.0`` / TypeError when a Pine array handle is fed to TA.
    """
    dst[i] = safe_float(val)
    return dst


def _pine_is_descending(order) -> bool:
    """True when *order* is descending (``order.descending`` / -1 / True / …)."""
    if order is None:
        return False
    if order is True or order == -1:
        return True
    if isinstance(order, str):
        return order.lower() in ("descending", "desc")
    return False


def safe_list_set(arr, index, value):
    """Pine ``array.set(id, index, value)`` with soft OOB recovery.

    Matches the interpret-path ``_builtin_array_set`` policy used by corpus
    Runtime: grow undersized lists up to a sanity cap, no-op on negative /
    non-int index or non-list handles. Avoids ``list assignment index out of
    range`` from raw ``__setitem__`` in object-mode compile.
    """
    if not isinstance(arr, list):
        return arr
    if index is None:
        return arr
    try:
        idx = int(index)
    except (TypeError, ValueError):
        return arr
    if idx < 0:
        return arr
    if idx >= len(arr):
        if idx >= _ARRAY_MAX_GROW:
            return arr
        arr.extend([None] * (idx + 1 - len(arr)))
    if idx < len(arr):
        arr[idx] = value
    return arr


def safe_list_append(arr, value):
    """Append to a real list; no-op when *arr* is float/None (misclassified series)."""
    if isinstance(arr, list):
        arr.append(value)
        return arr
    return arr


def safe_list_clear(arr):
    """Clear a real list; no-op for scalars (avoids float64.clear AttributeError)."""
    if isinstance(arr, list):
        arr.clear()


def array_set_at(arr, index, value):
    """``array.set`` with v6 negative-from-end.

    ``na`` does not write element 0. Positive out-of-range still grows via
    :func:`safe_list_set` (that helper no-ops on ``idx < 0`` for other callers).
    """
    if not isinstance(arr, list):
        return arr
    if index is None:
        return arr
    if isinstance(index, (float, np.floating)) and index != index:
        return arr
    try:
        i = int(index)
    except (TypeError, ValueError):
        return arr
    n = len(arr)
    if i < 0:
        i += n
        if 0 <= i < n:
            arr[i] = value
        return arr
    return safe_list_set(arr, i, value)


def array_remove_at(arr, index):
    """``array.remove``. ``na`` index raises; negative counts from the end.

    A ``na`` id returns ``na`` and does not raise. Does not use ``safe_int``
    (NaN → 0 would delete element 0).
    """
    if arr is None or (isinstance(arr, (float, np.floating)) and arr != arr):
        return np.nan
    if not isinstance(arr, list):
        pine_raise("array.remove takes array and valid index")
    if index is None or (isinstance(index, (float, np.floating)) and index != index):
        pine_raise("array.remove takes array and valid index")
    try:
        i = int(index)
    except (TypeError, ValueError):
        pine_raise("array.remove takes array and valid index")
    n = len(arr)
    if n <= 0:
        pine_raise("array.remove takes array and valid index")
    if i < 0:
        i += n
    if i < 0 or i >= n:
        pine_raise("array.remove takes array and valid index")
    return arr.pop(i)


def array_size_value(x):
    """``array.size``. ``na`` id is ``na``, not 0.

    Other values still go through :func:`safe_len`.
    """
    if x is None:
        return np.nan
    if isinstance(x, (float, np.floating)) and x != x:
        return np.nan
    return safe_len(x)


def safe_list_pop(arr, index=None):
    """Pop from a real list; return na when not a list / empty / OOB."""
    if not isinstance(arr, list) or not arr:
        return np.nan
    try:
        if index is None:
            return arr.pop()
        idx = int(index)
        if idx < 0 or idx >= len(arr):
            return np.nan
        return arr.pop(idx)
    except Exception:
        return np.nan


def safe_list_insert(arr, index, value):
    """Insert into a real list; no-op when *arr* is not a list / bad index."""
    if not isinstance(arr, list):
        return arr
    if index is None:
        return arr
    try:
        idx = int(index)
    except (TypeError, ValueError):
        return arr
    if idx < 0:
        return arr
    try:
        arr.insert(idx, value)
    except Exception:
        pass
    return arr


def _udt_sort_key(elem, sort_field):
    """Extract sort key from UDT dict / ObjectInstance-like for object-mode sorts."""
    if sort_field is None:
        if isinstance(elem, dict):
            # Prefer first non-meta field; skip compiler ``__type__`` marker
            for k, v in elem.items():
                if k != "__type__":
                    return v
            return next(iter(elem.values()), np.nan) if elem else np.nan
        return elem
    if isinstance(elem, dict):
        if isinstance(sort_field, str):
            return elem.get(sort_field, np.nan)
        try:
            idx = int(sort_field)
        except (TypeError, ValueError):
            return elem
        # Prefer field order without ``__type__``
        keys = [k for k in elem.keys() if k != "__type__"]
        if 0 <= idx < len(keys):
            return elem[keys[idx]]
        vals = list(elem.values())
        if 0 <= idx < len(vals):
            return vals[idx]
        return np.nan
    get_field = getattr(elem, "get_field", None)
    if callable(get_field):
        if isinstance(sort_field, str):
            try:
                return get_field(sort_field)
            except Exception:
                return np.nan
        if isinstance(sort_field, (int, float)) and not isinstance(sort_field, bool):
            udt = getattr(elem, "udt", None)
            fields = getattr(udt, "fields", None)
            if fields:
                names = list(fields.keys())
                idx = int(sort_field)
                if 0 <= idx < len(names):
                    try:
                        return get_field(names[idx])
                    except Exception:
                        return np.nan
    return elem


def _is_sort_na(v) -> bool:
    if v is None:
        return True
    try:
        return v != v  # NaN
    except Exception:
        return False


def array_sort(arr, order="ascending", sort_field=None):
    """Pine ``array.sort(id, order?, sort_field?)`` — in-place, na last.

    Object-mode helper. Supports UDT dict cells keyed by field name/index.
    """
    if not isinstance(arr, list):
        return arr
    reverse = _pine_is_descending(order)
    non_na = [x for x in arr if not _is_sort_na(x)]
    na_vals = [x for x in arr if _is_sort_na(x)]

    def _key(x):
        return _udt_sort_key(x, sort_field)

    try:
        non_na.sort(key=_key, reverse=reverse)
    except TypeError:
        non_na.sort(
            key=lambda x: (str(type(_key(x))), str(_key(x))),
            reverse=reverse,
        )
    arr[:] = non_na + na_vals
    return arr


def array_fill(arr, value, index_from=None, index_to=None):
    """Pine ``array.fill(id, value, index_from?, index_to?)`` half-open range.

    Also fills list-of-lists matrices cell-wise when *arr* is a matrix handle
    and no range is given.
    """
    if not isinstance(arr, list):
        return arr
    # Matrix (list-of-lists) full fill when no range
    if arr and isinstance(arr[0], list) and index_from is None and index_to is None:
        for row in arr:
            if isinstance(row, list):
                for c in range(len(row)):
                    row[c] = value
        return arr
    n = len(arr)
    if index_from is None:
        start = 0
    else:
        try:
            start = int(index_from)
        except (TypeError, ValueError):
            start = 0
    if index_to is None:
        end = n
    else:
        try:
            end = int(index_to)
        except (TypeError, ValueError):
            end = n
    start = max(start, 0)
    end = min(end, n)
    if end < start:
        return arr
    for i in range(start, end):
        arr[i] = value
    return arr


def array_mode(arr):
    """Pine ``array.mode(id)`` — most frequent value; na if empty or all unique.

    Matches reference-ish behaviour used by corpus tests (mode of multimodal → first
    max-frequency element; all-distinct → na).
    """
    if arr is None:
        return np.nan
    try:
        seq = list(arr)
    except TypeError:
        return np.nan
    if not seq:
        return np.nan
    from collections import Counter

    counts = Counter(seq)
    best_n = max(counts.values())
    if best_n <= 1 and len(counts) == len(seq):
        # All values unique → na (reference returns na when no mode)
        return np.nan
    # First element among those with max frequency (stable)
    for v in seq:
        if counts[v] == best_n:
            return v
    return np.nan


def array_standardize(arr):
    """Pine ``array.standardize(id)`` — z-score list; empty → []."""
    if arr is None:
        return []
    try:
        seq = [safe_float(x) for x in arr]
    except TypeError:
        return []
    if not seq:
        return []
    mu = float(np.nanmean(seq)) if seq else np.nan
    sd = float(np.nanstd(seq)) if seq else np.nan
    if not (sd == sd) or sd == 0.0:
        return [0.0 if (x == x) else np.nan for x in seq]
    return [((x - mu) / sd) if (x == x) else np.nan for x in seq]


def array_normalized(arr):
    """Pine ``array.normalized(id)`` — min-max to [0,1]; empty → []."""
    if arr is None:
        return []
    try:
        seq = [safe_float(x) for x in arr]
    except TypeError:
        return []
    if not seq:
        return []
    lo = float(np.nanmin(seq)) if seq else np.nan
    hi = float(np.nanmax(seq)) if seq else np.nan
    span = hi - lo if (hi == hi and lo == lo) else np.nan
    if not (span == span) or span == 0.0:
        return [0.0 if (x == x) else np.nan for x in seq]
    return [((x - lo) / span) if (x == x) else np.nan for x in seq]


def array_sort_indices(arr, order="ascending", sort_field=None):
    """Pine ``array.sort_indices(id, order?, sort_field?)`` → indices (na last).

    Object-mode helper used by the Numba compiler emit path. Optional
    *sort_field* keys UDT/dict elements (field name or field index).
    """
    if arr is None:
        return []
    try:
        seq = list(arr)
    except TypeError:
        return []
    if not seq:
        return []
    reverse = _pine_is_descending(order)

    non_na = [(val, idx) for idx, val in enumerate(seq) if not _is_sort_na(val)]
    na_idx = [idx for idx, val in enumerate(seq) if _is_sort_na(val)]

    def _key_pair(pair):
        return _udt_sort_key(pair[0], sort_field)

    try:
        non_na.sort(key=_key_pair, reverse=reverse)
    except TypeError:
        non_na.sort(
            key=lambda x: (str(type(_key_pair(x))), str(_key_pair(x))),
            reverse=reverse,
        )
    return [idx for _, idx in non_na] + na_idx


def _looks_like_udt(elem) -> bool:
    if elem is None:
        return False
    if isinstance(elem, dict) and "__type__" in elem:
        return True
    return getattr(elem, "get_field", None) is not None and getattr(elem, "udt", None) is not None


def _resolve_search_field(arr, sort_field):
    """Default *sort_field* to ``0`` (first field) on UDT arrays."""
    if sort_field is not None:
        return sort_field
    if not isinstance(arr, list):
        return None
    for x in arr:
        if x is None:
            continue
        if _looks_like_udt(x):
            return 0
        break
    return None


def _search_elem_key(elem, sort_field):
    if sort_field is None:
        return elem
    return _udt_sort_key(elem, sort_field)


def _search_target_key(value, sort_field):
    if sort_field is None:
        return value
    if _looks_like_udt(value):
        return _udt_sort_key(value, sort_field)
    return value


def _key_lt(left, right) -> bool:
    if left is None:
        return False
    if right is None:
        return True
    try:
        if left != left:  # NaN
            return False
        if right != right:
            return True
    except Exception:
        pass
    try:
        return left < right
    except TypeError:
        return (str(type(left)), str(left)) < (str(type(right)), str(right))


def _key_eq(left, right) -> bool:
    if left is None and right is None:
        return True
    if left is None or right is None:
        return False
    try:
        if left != left or right != right:  # NaN ≠ NaN for search
            return False
    except Exception:
        pass
    try:
        return left == right
    except Exception:
        return False


def _binary_search_by_field(arr, value, sort_field=None, side="any"):
    """Shared object-mode binary search; *side* is ``any`` / ``left`` / ``right``."""
    if not isinstance(arr, list):
        return -1
    sort_field = _resolve_search_field(arr, sort_field)
    target = _search_target_key(value, sort_field)
    n = len(arr)
    if side == "left":
        left, right = 0, n
        while left < right:
            mid = (left + right) // 2
            if _key_lt(_search_elem_key(arr[mid], sort_field), target):
                left = mid + 1
            else:
                right = mid
        if left < n and _key_eq(_search_elem_key(arr[left], sort_field), target):
            return left
        return -1
    if side == "right":
        left, right = 0, n
        while left < right:
            mid = (left + right) // 2
            if _key_lt(target, _search_elem_key(arr[mid], sort_field)):
                right = mid
            else:
                left = mid + 1
        if left > 0 and _key_eq(_search_elem_key(arr[left - 1], sort_field), target):
            return left - 1
        return -1
    lo, hi = 0, n - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        mid_k = _search_elem_key(arr[mid], sort_field)
        if _key_eq(mid_k, target):
            return mid
        if _key_lt(mid_k, target):
            lo = mid + 1
        else:
            hi = mid - 1
    return -1


def array_binary_search(arr, value, sort_field=None):
    """Pine ``array.binary_search(id, value, sort_field?)`` → index or -1.

    UDT arrays compare *sort_field* (const int index, default 0, or const
    string name). The array must be sorted by that field in ascending order.
    """
    return _binary_search_by_field(arr, value, sort_field, side="any")


def array_binary_search_leftmost(arr, value, sort_field=None):
    """Pine ``array.binary_search_leftmost(id, value, sort_field?)`` → first index or -1."""
    return _binary_search_by_field(arr, value, sort_field, side="left")


def array_binary_search_rightmost(arr, value, sort_field=None):
    """Pine ``array.binary_search_rightmost(id, value, sort_field?)`` → last index or -1."""
    return _binary_search_by_field(arr, value, sort_field, side="right")


def _matrix_ncols(m) -> int:
    if m is None or isinstance(
        m, (bool, np.bool_, str, bytes, dict, set, float, int, complex, np.floating, np.integer)
    ):
        return 0
    if not m:
        return 0
    try:
        return len(m[0]) if m[0] is not None else 0
    except (TypeError, IndexError):
        return 0


def _matrix_ensure(m):
    """Coerce *m* to a mutable list-of-lists matrix handle.

    Numpy/Python scalars are not matrices — return ``[]`` rather than calling
    ``len()`` (TypeError: object of type 'numpy.float64' has no len()).
    """
    if m is None or isinstance(
        m, (bool, np.bool_, str, bytes, dict, set, float, int, complex, np.floating, np.integer)
    ):
        return []
    if isinstance(m, np.ndarray) and m.ndim == 0:
        return []
    if isinstance(m, list):
        return m
    try:
        return [list(row) for row in m]
    except TypeError:
        return []


def matrix_set(m, row, col, value):
    """Set ``m[row][col] = value``; return *m*. Soft no-op on bad index/handle."""
    if not isinstance(m, list):
        return m
    try:
        r = int(row)
        c = int(col)
    except (TypeError, ValueError):
        return m
    if r < 0 or c < 0 or r >= len(m):
        return m
    row_data = m[r]
    if not isinstance(row_data, list) or c >= len(row_data):
        return m
    row_data[c] = value
    return m


def matrix_add_row(m, *rest):
    """Pine ``matrix.add_row(id)`` / ``(id, array)`` / ``(id, row, array)``.

    Mutates list-of-lists *m* in place and returns it.
    """
    m = _matrix_ensure(m)
    row_idx = None
    row_data = None
    if len(rest) == 1:
        if isinstance(rest[0], (list, tuple)):
            row_data = list(rest[0])
        else:
            try:
                row_idx = int(rest[0])
            except (TypeError, ValueError):
                row_idx = None
    elif len(rest) >= 2:
        try:
            row_idx = int(rest[0]) if rest[0] is not None else None
        except (TypeError, ValueError):
            row_idx = None
        if isinstance(rest[1], (list, tuple)):
            row_data = list(rest[1])
        elif rest[1] is not None:
            try:
                row_data = list(rest[1])
            except TypeError:
                row_data = None

    cols = _matrix_ncols(m)
    if row_data is None:
        row_data = [np.nan] * cols
    elif cols > 0:
        if len(row_data) < cols:
            row_data = list(row_data) + [np.nan] * (cols - len(row_data))
        elif len(row_data) > cols:
            row_data = list(row_data[:cols])
    else:
        row_data = list(row_data)

    if row_idx is None or row_idx >= len(m):
        m.append(row_data)
    else:
        m.insert(max(0, int(row_idx)), row_data)
    return m


def matrix_add_col(m, *rest):
    """Pine ``matrix.add_col(id)`` / ``(id, array)`` / ``(id, column, array)``.

    Mutates list-of-lists *m* in place and returns it.
    """
    m = _matrix_ensure(m)
    col_idx = None
    col_data = None
    if len(rest) == 1:
        if isinstance(rest[0], (list, tuple)):
            col_data = list(rest[0])
        else:
            try:
                col_idx = int(rest[0])
            except (TypeError, ValueError):
                col_idx = None
    elif len(rest) >= 2:
        try:
            col_idx = int(rest[0]) if rest[0] is not None else None
        except (TypeError, ValueError):
            col_idx = None
        if isinstance(rest[1], (list, tuple)):
            col_data = list(rest[1])
        elif rest[1] is not None:
            try:
                col_data = list(rest[1])
            except TypeError:
                col_data = None

    nrows = len(m)
    if col_data is None:
        col_data = [np.nan] * nrows
    else:
        col_data = list(col_data)

    # Empty matrix: column data defines row count (one element per new row).
    if nrows == 0:
        for v in col_data:
            m.append([v])
        return m

    if len(col_data) < nrows:
        col_data = col_data + [np.nan] * (nrows - len(col_data))
    elif len(col_data) > nrows:
        col_data = col_data[:nrows]

    ncols = _matrix_ncols(m)
    insert_at = ncols if col_idx is None else max(0, min(int(col_idx), ncols))
    for i, raw_row in enumerate(m):
        row = raw_row if isinstance(raw_row, list) else list(raw_row)
        m[i] = row
        row.insert(insert_at, col_data[i])
    return m


def matrix_remove_row(m, index=0):
    """Pine ``matrix.remove_row(id, row)`` → removed row as list; mutates *m*."""
    m = _matrix_ensure(m)
    try:
        i = int(index)
    except (TypeError, ValueError):
        i = 0
    if not m or not (0 <= i < len(m)):
        return []
    return list(m.pop(i))


def matrix_remove_col(m, index=0):
    """Pine ``matrix.remove_col(id, column)`` → removed col as list; mutates *m*."""
    m = _matrix_ensure(m)
    try:
        i = int(index)
    except (TypeError, ValueError):
        i = 0
    ncols = _matrix_ncols(m)
    if not m or not (0 <= i < ncols):
        return []
    removed = []
    for row in m:
        if isinstance(row, list) and 0 <= i < len(row):
            removed.append(row.pop(i))
        else:
            removed.append(np.nan)
    # Drop empty rows if matrix becomes 0-col (keep row shells for handle stability)
    return removed


def matrix_reshape(m, rows, cols):
    """Pine ``matrix.reshape(id, rows, columns)`` — in-place reshape; returns *m*."""
    m = _matrix_ensure(m)
    try:
        rows_i = int(rows)
        cols_i = int(cols)
    except (TypeError, ValueError):
        return m
    if rows_i < 0 or cols_i < 0:
        return m
    flat = [elem for row in m for elem in (row if isinstance(row, (list, tuple)) else [row])]
    need = rows_i * cols_i
    if len(flat) < need:
        flat = flat + [np.nan] * (need - len(flat))
    else:
        flat = flat[:need]
    new_data = [[flat[r * cols_i + c] for c in range(cols_i)] for r in range(rows_i)]
    m.clear()
    m.extend(new_data)
    return m


def matrix_swap_rows(m, row1, row2):
    """Pine ``matrix.swap_rows(id, row1, row2)`` — in-place; returns *m*."""
    m = _matrix_ensure(m)
    try:
        r1 = int(row1)
        r2 = int(row2)
    except (TypeError, ValueError):
        return m
    n = len(m)
    if 0 <= r1 < n and 0 <= r2 < n:
        m[r1], m[r2] = m[r2], m[r1]
    return m


def matrix_swap_columns(m, col1, col2):
    """Pine ``matrix.swap_columns(id, col1, col2)`` — in-place; returns *m*."""
    m = _matrix_ensure(m)
    try:
        c1 = int(col1)
        c2 = int(col2)
    except (TypeError, ValueError):
        return m
    ncols = _matrix_ncols(m)
    if not (0 <= c1 < ncols and 0 <= c2 < ncols):
        return m
    for row in m:
        if isinstance(row, list) and c1 < len(row) and c2 < len(row):
            row[c1], row[c2] = row[c2], row[c1]
    return m


def sequence_from_series(src, length=None, shift=0, direction_forward=True, i=None):
    """Best-effort ``*.sequence_from_series`` stub → list of recent values.

    ``src`` may be a full float series array or a scalar. Used by library
    helpers that sample a window; length defaults to available history.
    """
    try:
        length_i = int(length) if length is not None else 0
    except (TypeError, ValueError):
        length_i = 0
    try:
        shift_i = int(shift) if shift is not None else 0
    except (TypeError, ValueError):
        shift_i = 0
    if isinstance(src, (list, tuple)):
        data = list(src)
    elif isinstance(src, np.ndarray):
        data = src.tolist()
    else:
        return [safe_float(src)]
    n = len(data)
    if n == 0:
        return []
    end = n - 1 - shift_i if i is None else int(i) - shift_i
    if end < 0:
        return []
    if length_i <= 0:
        length_i = end + 1
    start = max(0, end - length_i + 1)
    window = [safe_float(data[j]) for j in range(start, end + 1)]
    if not direction_forward:
        window.reverse()
    return window


# ---------------------------------------------------------------------------
# Incremental TA (``*_inc``) — fixed-size ``st`` vectors from CompilerVisitor
# ---------------------------------------------------------------------------


@numba.njit(cache=True)
def numba_ema_inc(arr, period, i, st):
    """Incremental EMA. ``st`` is length-2: [ema, last_i]; last_i nan → none.

    Sequential bar calls are O(1) amortized; gaps catch up from last_i+1.

    Seeding is NaN-window-safe: while the accumulator is still NaN and
    ``j >= period-1``, try SMA over ``arr[j-period+1 : j+1]`` only when every
    sample is finite. Nested EMAs (DEMA via ``ema(ema(...))``) and RMA-of-TR
    style inputs with leading NaNs eventually produce values instead of
    poisoning the seed forever.

    Same SMA-seed contract as :func:`numba_ema` / interpret ``_ema_inc_update``.
    """
    period = int(period)
    if period <= 0 or i < 0:
        return np.nan
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = np.nan
    alpha = 2.0 / (period + 1.0)
    ema = st[0]
    for j in range(last + 1, i + 1):
        if j < period - 1:
            ema = np.nan
        elif np.isnan(ema):
            sum_val = 0.0
            ok = True
            start = j - period + 1
            for k in range(period):
                v = arr[start + k]
                if np.isnan(v):
                    ok = False
                    break
                sum_val += v
            ema = sum_val / period if ok else np.nan
        else:
            ema = alpha * arr[j] + (1.0 - alpha) * ema
    st[0] = ema
    st[1] = float(i)
    if i < period - 1:
        return np.nan
    return ema


@numba.njit(cache=True)
def numba_rma_inc(arr, period, i, st):
    """Incremental Wilder RMA. ``st``: [rma, last_i].

    NaN-window-safe SMA seed (same policy as ``numba_ema_inc``). Critical for
    ATR-via-``rma(tr)`` and expanded ADX/DMI (``rma(plusDM)``) where the
    source is NaN on bar 0 — without a sliding all-finite seed, compile ADX
    stayed ~0 after warmup while interpret rose.
    After seed, NaN inputs hold the previous RMA (interpret ``_rma_inc_update``).
    """
    period = int(period)
    if period <= 0 or i < 0:
        return np.nan
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = np.nan
    alpha = 1.0 / period
    rma = st[0]
    for j in range(last + 1, i + 1):
        if j < period - 1:
            rma = np.nan
        elif np.isnan(rma):
            ssum = 0.0
            ok = True
            start = j - period + 1
            for k in range(period):
                v = arr[start + k]
                if np.isnan(v):
                    ok = False
                    break
                ssum += v
            rma = ssum / period if ok else np.nan
        else:
            v = arr[j]
            if not np.isnan(v):
                rma = alpha * v + (1.0 - alpha) * rma
    st[0] = rma
    st[1] = float(i)
    if i < period - 1:
        return np.nan
    return rma


@numba.njit(cache=True)
def numba_atr_inc(high, low, close, period, i, st):
    """Incremental ATR (Wilder RMA of TR). ``st``: [rma_acc, last_i].

    Matches ``numba_atr``: the first bar's TR is ``high - low``, so the first
    value lands at ``i == period - 1``.
    """
    period = int(period)
    if period <= 0 or i < 0:
        return np.nan
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = np.nan

    alpha = 1.0 / period
    if last < period - 1:
        if i < period - 1:
            st[0] = np.nan
            st[1] = float(i)
            return np.nan
        ssum = high[0] - low[0]
        for j in range(1, period):
            ssum += max(
                high[j] - low[j],
                abs(high[j] - close[j - 1]),
                abs(low[j] - close[j - 1]),
            )
        acc = ssum / period
        start = period
    else:
        acc = st[0]
        start = last + 1

    for j in range(start, i + 1):
        tr = max(
            high[j] - low[j],
            abs(high[j] - close[j - 1]),
            abs(low[j] - close[j - 1]),
        )
        acc = alpha * tr + (1.0 - alpha) * acc

    st[0] = acc
    st[1] = float(i)
    return acc


@numba.njit(cache=True)
def numba_macd_inc(arr, fast, slow, signal, i, st):
    """Incremental MACD. ``st``: [ema_f, ema_s, sig, last_i, seed_n, seed_sum].

    SMA seed on fast/slow/signal (matches ``numba_macd`` / interpret).
    ``st`` must have length >= 6.
    """
    fast = int(fast)
    slow = int(slow)
    signal = int(signal)
    if fast <= 0 or slow <= 0 or signal <= 0 or i < 0:
        return np.nan, np.nan, np.nan

    if np.isnan(st[3]):
        last = -1
    else:
        last = int(st[3])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
        st[2] = np.nan
        st[4] = np.nan
        st[5] = np.nan

    alpha_f = 2.0 / (fast + 1.0)
    alpha_s = 2.0 / (slow + 1.0)
    alpha_sig = 2.0 / (signal + 1.0)

    ema_f = st[0]
    ema_s = st[1]
    sig = st[2]
    seed_n = 0 if np.isnan(st[4]) else int(st[4])
    seed_sum = 0.0 if np.isnan(st[5]) else st[5]

    for j in range(last + 1, i + 1):
        # Fast EMA: seed at fast-1, advance on later bars (including through slow-1)
        if j == fast - 1:
            sum_f = 0.0
            for k in range(fast):
                sum_f += arr[k]
            ema_f = sum_f / fast
        elif j >= fast:
            ema_f = alpha_f * arr[j] + (1.0 - alpha_f) * ema_f

        if j == slow - 1:
            sum_s = 0.0
            for k in range(slow):
                sum_s += arr[k]
            ema_s = sum_s / slow
        elif j >= slow:
            ema_s = alpha_s * arr[j] + (1.0 - alpha_s) * ema_s

        if j >= slow - 1 and not np.isnan(ema_f) and not np.isnan(ema_s):
            macd_j = ema_f - ema_s
            if seed_n < signal:
                seed_sum += macd_j
                seed_n += 1
                if seed_n == signal:
                    sig = seed_sum / signal
            else:
                sig = alpha_sig * macd_j + (1.0 - alpha_sig) * sig

    st[0] = ema_f
    st[1] = ema_s
    st[2] = sig
    st[3] = float(i)
    st[4] = float(seed_n)
    st[5] = seed_sum

    if i < slow - 1:
        return np.nan, np.nan, np.nan
    macd_val = ema_f - ema_s
    if seed_n < signal:
        return macd_val, np.nan, np.nan
    return macd_val, sig, macd_val - sig


@numba.njit(cache=True)
def numba_cum_inc(arr, i, st):
    """Incremental cum. ``st``: [sum, last_i]."""
    if i < 0:
        return np.nan
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = 0.0
    s = 0.0 if np.isnan(st[0]) or last < 0 else st[0]
    for j in range(last + 1, i + 1):
        v = arr[j]
        if not np.isnan(v):
            s += v
    st[0] = s
    st[1] = float(i)
    return s


@numba.njit(cache=True)
def _numba_pine_eq_jit(a, b):
    """Pine ``==``: ``na==na`` is True; any other comparison with ``na`` is False."""
    a_na = a != a  # NaN
    b_na = b != b
    if a_na and b_na:
        return True
    if a_na or b_na:
        return False
    return a == b


def numba_pine_eq(a, b):
    """Pine ``==``; None/NA → nan (object-mode UDT fields)."""
    fa = _as_njit_float(a)
    fb = _as_njit_float(b)
    return _numba_pine_eq_jit(fa, fb)


_register_njit_overload(numba_pine_eq, _numba_pine_eq_jit)


@numba.njit(cache=True)
def _numba_pine_ne_jit(a, b):
    """Pine ``!=``: any comparison involving ``na`` is False (incl. ``na!=na``)."""
    if a != a or b != b:  # either NaN
        return False
    return a != b


def numba_pine_ne(a, b):
    """Pine ``!=``; None/NA → nan (object-mode UDT fields)."""
    fa = _as_njit_float(a)
    fb = _as_njit_float(b)
    return _numba_pine_ne_jit(fa, fb)


_register_njit_overload(numba_pine_ne, _numba_pine_ne_jit)


@numba.njit(cache=True)
def numba_vwap_inc(src, vol, i, st):
    """Incremental VWAP. ``st``: [cum_pv, cum_v, last_i]."""
    if i < 0:
        return np.nan
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = 0.0
        st[1] = 0.0
    cum_pv = 0.0 if last < 0 or np.isnan(st[0]) else st[0]
    cum_v = 0.0 if last < 0 or np.isnan(st[1]) else st[1]
    for j in range(last + 1, i + 1):
        p = src[j]
        v = vol[j]
        if np.isnan(p) or np.isnan(v):
            continue
        cum_pv += p * v
        cum_v += v
    st[0] = cum_pv
    st[1] = cum_v
    st[2] = float(i)
    if cum_v == 0.0:
        return np.nan
    return cum_pv / cum_v


@numba.njit(cache=True)
def numba_vwap_anchor_inc(src, vol, anchor, i, st):
    """Incremental VWAP with anchor reset. ``st``: [cum_pv, cum_v, last_i].

    When ``anchor[j]`` is non-zero / true, the cumulative window restarts at
    bar ``j`` (includes bar ``j`` in the new window) — reference ``ta.vwap(src, anchor)``.
    """
    if i < 0:
        return np.nan
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = 0.0
        st[1] = 0.0
    cum_pv = 0.0 if last < 0 or np.isnan(st[0]) else st[0]
    cum_v = 0.0 if last < 0 or np.isnan(st[1]) else st[1]
    for j in range(last + 1, i + 1):
        a = anchor[j]
        if not np.isnan(a) and a != 0.0:
            cum_pv = 0.0
            cum_v = 0.0
        p = src[j]
        v = vol[j]
        if np.isnan(p) or np.isnan(v):
            continue
        cum_pv += p * v
        cum_v += v
    st[0] = cum_pv
    st[1] = cum_v
    st[2] = float(i)
    if cum_v == 0.0:
        return np.nan
    return cum_pv / cum_v


@numba.njit(cache=True)
def numba_vwap_bands_inc(src, vol, anchor, mult, i, st):
    """Anchored VWAP plus volume-weighted stdev bands.

    ``st``: [cum_pv, cum_v, cum_p2v, last_i]. Returns ``(vwap, upper, lower)``
    matching reference ``ta.vwap(source, anchor, stdev_mult)``.
    Variance is ``E[x^2] - E[x]^2`` over the current anchor window (volume
    weights). Single-sample windows have stdev 0 so bands equal VWAP.
    """
    if i < 0:
        return np.nan, np.nan, np.nan
    if np.isnan(st[3]):
        last = -1
    else:
        last = int(st[3])
    if i < last:
        last = -1
        st[0] = 0.0
        st[1] = 0.0
        st[2] = 0.0
    cum_pv = 0.0 if last < 0 or np.isnan(st[0]) else st[0]
    cum_v = 0.0 if last < 0 or np.isnan(st[1]) else st[1]
    cum_p2v = 0.0 if last < 0 or np.isnan(st[2]) else st[2]
    for j in range(last + 1, i + 1):
        a = anchor[j]
        if not np.isnan(a) and a != 0.0:
            cum_pv = 0.0
            cum_v = 0.0
            cum_p2v = 0.0
        p = src[j]
        v = vol[j]
        if np.isnan(p) or np.isnan(v):
            continue
        cum_pv += p * v
        cum_v += v
        cum_p2v += p * p * v
    st[0] = cum_pv
    st[1] = cum_v
    st[2] = cum_p2v
    st[3] = float(i)
    if cum_v == 0.0:
        return np.nan, np.nan, np.nan
    vwap = cum_pv / cum_v
    var = cum_p2v / cum_v - vwap * vwap
    var = max(var, 0.0)
    sd = np.sqrt(var)
    m = float(mult)
    return vwap, vwap + sd * m, vwap - sd * m


@numba.njit(cache=True)
def numba_obv_inc(close, vol, i, st):
    """Incremental OBV. ``st``: [obv, last_i]. Matches ``numba_obv``."""
    if i < 0:
        return np.nan
    if i < 2:
        st[0] = 0.0
        st[1] = float(i)
        return 0.0
    if np.isnan(st[1]):
        last = 1
    else:
        last = int(st[1])
    if i < last:
        last = 1
        st[0] = 0.0
    obv = 0.0 if last < 2 or np.isnan(st[0]) else st[0]
    start = 2 if last < 2 else last + 1
    for j in range(start, i + 1):
        if close[j] > close[j - 1]:
            obv += vol[j]
        elif close[j] < close[j - 1]:
            obv -= vol[j]
    st[0] = obv
    st[1] = float(i)
    return obv


@numba.njit(cache=True)
def numba_nvi_inc(close, vol, i, st):
    """Incremental NVI. ``st``: [nvi, prev_c, prev_v, last_i].

    Seed 1000 on bar 0. Later bars multiply by ``(1 + close_change)`` when
    volume decreases. Matches interpret ``_nvi_inc_update``.
    """
    if i < 0:
        return np.nan
    if i == 0:
        st[0] = 1000.0
        st[1] = close[0]
        st[2] = vol[0] if not np.isnan(vol[0]) else 0.0
        st[3] = 0.0
        return 1000.0
    prev_i = int(st[3]) if not np.isnan(st[3]) else -1
    if prev_i == i:
        return st[0]
    if prev_i != i - 1:
        nvi = 1000.0
        for j in range(1, i + 1):
            c0 = close[j - 1]
            c1 = close[j]
            v0 = vol[j - 1]
            v1 = vol[j]
            vv0 = 0.0 if np.isnan(v0) else v0
            vv1 = 0.0 if np.isnan(v1) else v1
            if not (np.isnan(c0) or np.isnan(c1)):
                ch = 0.0 if c0 == 0.0 else (c1 - c0) / c0
                if vv1 < vv0:
                    nvi = nvi * (1.0 + ch)
        st[0] = nvi
        st[1] = close[i]
        st[2] = vol[i] if not np.isnan(vol[i]) else 0.0
        st[3] = float(i)
        return nvi
    nvi = st[0] if not np.isnan(st[0]) else 1000.0
    c0 = st[1]
    c1 = close[i]
    vv0 = 0.0 if np.isnan(st[2]) else st[2]
    vv1 = 0.0 if np.isnan(vol[i]) else vol[i]
    if not (np.isnan(c0) or np.isnan(c1)):
        ch = 0.0 if c0 == 0.0 else (c1 - c0) / c0
        if vv1 < vv0:
            nvi = nvi * (1.0 + ch)
        st[1] = c1
    st[0] = nvi
    st[2] = vv1
    st[3] = float(i)
    return nvi


@numba.njit(cache=True)
def numba_pvi_inc(close, vol, i, st):
    """Incremental PVI. ``st``: [pvi, prev_c, prev_v, last_i].

    Seed 1000 on bar 0. Later bars multiply by ``(1 + close_change)`` when
    volume increases. Matches interpret ``_pvi_inc_update``.
    """
    if i < 0:
        return np.nan
    if i == 0:
        st[0] = 1000.0
        st[1] = close[0]
        st[2] = vol[0] if not np.isnan(vol[0]) else 0.0
        st[3] = 0.0
        return 1000.0
    prev_i = int(st[3]) if not np.isnan(st[3]) else -1
    if prev_i == i:
        return st[0]
    if prev_i != i - 1:
        pvi = 1000.0
        for j in range(1, i + 1):
            c0 = close[j - 1]
            c1 = close[j]
            v0 = vol[j - 1]
            v1 = vol[j]
            vv0 = 0.0 if np.isnan(v0) else v0
            vv1 = 0.0 if np.isnan(v1) else v1
            if not (np.isnan(c0) or np.isnan(c1)):
                ch = 0.0 if c0 == 0.0 else (c1 - c0) / c0
                if vv1 > vv0:
                    pvi = pvi * (1.0 + ch)
        st[0] = pvi
        st[1] = close[i]
        st[2] = vol[i] if not np.isnan(vol[i]) else 0.0
        st[3] = float(i)
        return pvi
    pvi = st[0] if not np.isnan(st[0]) else 1000.0
    c0 = st[1]
    c1 = close[i]
    vv0 = 0.0 if np.isnan(st[2]) else st[2]
    vv1 = 0.0 if np.isnan(vol[i]) else vol[i]
    if not (np.isnan(c0) or np.isnan(c1)):
        ch = 0.0 if c0 == 0.0 else (c1 - c0) / c0
        if vv1 > vv0:
            pvi = pvi * (1.0 + ch)
        st[1] = c1
    st[0] = pvi
    st[2] = vv1
    st[3] = float(i)
    return pvi


@numba.njit(cache=True)
def numba_sma_inc(arr, period, i, st):
    """O(1) rolling SMA. ``st``: [sum, last_i]. Matches ``numba_sma``."""
    period = int(period)
    if period <= 0 or i < 0:
        return np.nan
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = np.nan
    s = st[0]
    for j in range(last + 1, i + 1):
        if j < period - 1:
            s = np.nan
        elif j == period - 1:
            s = 0.0
            ok = True
            for k in range(period):
                v = arr[k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
            if not ok:
                s = np.nan
        elif np.isnan(s):
            s = 0.0
            ok = True
            for k in range(period):
                v = arr[j - k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
            if not ok:
                s = np.nan
        else:
            old = arr[j - period]
            new = arr[j]
            if np.isnan(old) or np.isnan(new):
                s = np.nan
            else:
                s = s - old + new
    st[0] = s
    st[1] = float(i)
    if i < period - 1 or np.isnan(s):
        return np.nan
    return s / period


@numba.njit(cache=True)
def numba_sum_inc(arr, period, i, st):
    """O(1) rolling sum. ``st``: [sum, last_i]. Matches ``numba_sum``."""
    # Same window sum as SMA without divide
    period = int(period)
    if period <= 0 or i < 0:
        return np.nan
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = np.nan
    s = st[0]
    for j in range(last + 1, i + 1):
        if j < period - 1:
            s = np.nan
        elif j == period - 1:
            s = 0.0
            ok = True
            for k in range(period):
                v = arr[k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
            if not ok:
                s = np.nan
        elif np.isnan(s):
            s = 0.0
            ok = True
            for k in range(period):
                v = arr[j - k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
            if not ok:
                s = np.nan
        else:
            old = arr[j - period]
            new = arr[j]
            if np.isnan(old) or np.isnan(new):
                s = np.nan
            else:
                s = s - old + new
    st[0] = s
    st[1] = float(i)
    if i < period - 1 or np.isnan(s):
        return np.nan
    return s


@numba.njit(cache=True)
def numba_stdev_inc(arr, period, i, st):
    """O(1) population stdev. ``st``: [sum, sumsq, last_i]. Matches ``numba_stdev``."""
    period = int(period)
    if period <= 1 or i < 0:
        return np.nan
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
    s = st[0]
    sq = st[1]
    for j in range(last + 1, i + 1):
        if j < period - 1:
            s = np.nan
            sq = np.nan
        elif j == period - 1:
            s = 0.0
            sq = 0.0
            ok = True
            for k in range(period):
                v = arr[k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
                sq += v * v
            if not ok:
                s = np.nan
                sq = np.nan
        elif np.isnan(s):
            s = 0.0
            sq = 0.0
            ok = True
            for k in range(period):
                v = arr[j - k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
                sq += v * v
            if not ok:
                s = np.nan
                sq = np.nan
        else:
            old = arr[j - period]
            new = arr[j]
            if np.isnan(old) or np.isnan(new):
                s = np.nan
                sq = np.nan
            else:
                s = s - old + new
                sq = sq - old * old + new * new
    st[0] = s
    st[1] = sq
    st[2] = float(i)
    if i < period - 1 or np.isnan(s):
        return np.nan
    mean = s / period
    var = (sq - s * mean) / period
    # floating cancellation
    var = max(var, 0.0)
    return np.sqrt(var)


@numba.njit(cache=True)
def numba_variance_inc(arr, period, i, st):
    """O(1) population variance. ``st``: [sum, sumsq, last_i]. Matches ``numba_variance``."""
    period = int(period)
    if period <= 1 or i < 0:
        return np.nan
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
    s = st[0]
    sq = st[1]
    for j in range(last + 1, i + 1):
        if j < period - 1:
            s = np.nan
            sq = np.nan
        elif j == period - 1:
            s = 0.0
            sq = 0.0
            ok = True
            for k in range(period):
                v = arr[k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
                sq += v * v
            if not ok:
                s = np.nan
                sq = np.nan
        elif np.isnan(s):
            s = 0.0
            sq = 0.0
            ok = True
            for k in range(period):
                v = arr[j - k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
                sq += v * v
            if not ok:
                s = np.nan
                sq = np.nan
        else:
            old = arr[j - period]
            new = arr[j]
            if np.isnan(old) or np.isnan(new):
                s = np.nan
                sq = np.nan
            else:
                s = s - old + new
                sq = sq - old * old + new * new
    st[0] = s
    st[1] = sq
    st[2] = float(i)
    if i < period - 1 or np.isnan(s):
        return np.nan
    mean = s / period
    var = (sq - s * mean) / period
    var = max(var, 0.0)
    return var


@numba.njit(cache=True)
def numba_bb_inc(arr, period, mult, i, st):
    """Incremental Bollinger. ``st``: [sum, sumsq, last_i]. Matches ``numba_bb``."""
    period = int(period)
    sd = numba_stdev_inc(arr, period, i, st)
    if np.isnan(sd):
        return np.nan, np.nan, np.nan
    # st[0] is sum after stdev_inc
    mid = st[0] / period
    return mid, mid + mult * sd, mid - mult * sd


@numba.njit(cache=True)
def numba_kc_inc(src, high, low, close, period, mult, i, st):
    """Incremental Keltner. ``st``: [ema, ema_last_i, atr_rma, atr_last_i].

    Matches ``numba_kc`` / interpret ``_kc_inc_update`` (EMA mid ± mult * ATR).
    """
    period = int(period)
    # Local EMA state slice
    ema_st = np.empty(2, dtype=np.float64)
    ema_st[0] = st[0]
    ema_st[1] = st[1]
    mid = numba_ema_inc(src, period, i, ema_st)
    st[0] = ema_st[0]
    st[1] = ema_st[1]
    # Local ATR state slice
    atr_st = np.empty(2, dtype=np.float64)
    atr_st[0] = st[2]
    atr_st[1] = st[3]
    atr = numba_atr_inc(high, low, close, period, i, atr_st)
    st[2] = atr_st[0]
    st[3] = atr_st[1]
    if np.isnan(mid):
        return np.nan, np.nan, np.nan
    # atr na during warmup → width 0 (same as interpret atr_val is None)
    atr_f = 0.0 if np.isnan(atr) else atr
    width = float(mult) * atr_f
    return mid, mid + width, mid - width


@numba.njit(cache=True)
def numba_rsi_inc(arr, period, i, st):
    """O(1) Wilder RSI. ``st``: [avg_gain, avg_loss, last_i]. Matches ``numba_rsi``.

    Seed at ``i == period`` with SMA of first ``period`` deltas; later bars use
    RMA (``alpha = 1/period``) on gain/loss — same as interpret ``_rsi_inc_update``.
    """
    period = int(period)
    if period <= 0 or i < 0:
        return np.nan
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
    avg_gain = st[0]
    avg_loss = st[1]
    alpha = 1.0 / period
    for j in range(last + 1, i + 1):
        if j < period:
            avg_gain = np.nan
            avg_loss = np.nan
        elif j == period:
            g = 0.0
            l = 0.0
            for k in range(1, period + 1):
                delta = arr[k] - arr[k - 1]
                if delta >= 0.0:
                    g += delta
                else:
                    l -= delta
            avg_gain = g / period
            avg_loss = l / period
        elif np.isnan(avg_gain):
            # Catch-up seed if state was lost
            g = 0.0
            l = 0.0
            for k in range(1, period + 1):
                delta = arr[k] - arr[k - 1]
                if delta >= 0.0:
                    g += delta
                else:
                    l -= delta
            avg_gain = g / period
            avg_loss = l / period
            for k in range(period + 1, j + 1):
                delta = arr[k] - arr[k - 1]
                gain = delta if delta >= 0.0 else 0.0
                loss = -delta if delta < 0.0 else 0.0
                avg_gain = alpha * gain + (1.0 - alpha) * avg_gain
                avg_loss = alpha * loss + (1.0 - alpha) * avg_loss
        else:
            delta = arr[j] - arr[j - 1]
            gain = delta if delta >= 0.0 else 0.0
            loss = -delta if delta < 0.0 else 0.0
            avg_gain = alpha * gain + (1.0 - alpha) * avg_gain
            avg_loss = alpha * loss + (1.0 - alpha) * avg_loss
    st[0] = avg_gain
    st[1] = avg_loss
    st[2] = float(i)
    if i < period or np.isnan(avg_gain):
        return np.nan
    if avg_loss == 0.0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


@numba.njit(cache=True)
def numba_tsi_inc(arr, short_len, long_len, i, st):
    """Incremental TSI. ``st``: [ema_m, ema_a, short_m, short_a, phase, last_i].

    ``phase`` is the short-seed sample count (0..short_len). When equal to
    ``short_len``, short_* hold EMA values; while 0 < phase < short_len they
    hold the running sum for the short SMA seed (matching ``numba_tsi``).
    """
    short_len = int(short_len)
    long_len = int(long_len)
    if short_len <= 0 or long_len <= 0 or i < 0:
        return np.nan
    need = long_len + short_len - 1
    if np.isnan(st[5]):
        last = 0
    else:
        last = int(st[5])
    if i < last:
        last = 0
        st[0] = np.nan
        st[1] = np.nan
        st[2] = np.nan
        st[3] = np.nan
        st[4] = 0.0

    alpha_l = 2.0 / (long_len + 1.0)
    alpha_s = 2.0 / (short_len + 1.0)
    ema_m = st[0]
    ema_a = st[1]
    short_m = st[2]
    short_a = st[3]
    phase = 0 if np.isnan(st[4]) else int(st[4])

    # Replay from last+1, but long seed needs bars 1..long_len first
    start = last + 1 if last > 0 else 1
    for j in range(start, i + 1):
        if j < long_len:
            continue
        if j == long_len:
            sum_m = 0.0
            sum_a = 0.0
            for k in range(1, long_len + 1):
                mom = arr[k] - arr[k - 1]
                sum_m += mom
                sum_a += abs(mom)
            ema_m = sum_m / long_len
            ema_a = sum_a / long_len
            # Begin short SMA seed with this first long-EMA sample
            short_m = ema_m
            short_a = ema_a
            phase = 1
            if phase == short_len:
                # short_len == 1: already final short EMA seed
                pass
            continue
        # j > long_len
        mom = arr[j] - arr[j - 1]
        ema_m = alpha_l * mom + (1.0 - alpha_l) * ema_m
        ema_a = alpha_l * abs(mom) + (1.0 - alpha_l) * ema_a
        if phase < short_len:
            short_m = short_m + ema_m
            short_a = short_a + ema_a
            phase += 1
            if phase == short_len:
                short_m = short_m / short_len
                short_a = short_a / short_len
        else:
            short_m = alpha_s * ema_m + (1.0 - alpha_s) * short_m
            short_a = alpha_s * ema_a + (1.0 - alpha_s) * short_a

    st[0] = ema_m
    st[1] = ema_a
    st[2] = short_m
    st[3] = short_a
    st[4] = float(phase)
    st[5] = float(i)

    if i < need or phase < short_len:
        return np.nan
    if short_a == 0.0:
        return 0.0
    return short_m / short_a


@numba.njit(cache=True)
def numba_highest_inc(arr, period, i, st):
    """Amortized sliding-window max. ``st``: [max_val, max_idx, last_i].

    Matches :func:`numba_highest` / interpret: NaN until full ``period`` bars
    (``i < period - 1``). State still advances for catch-up / rewind.
    """
    period = int(period)
    if period <= 0 or i < 0:
        return np.nan
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
    m = st[0]
    mi = -1 if np.isnan(st[1]) else int(st[1])
    for j in range(last + 1, i + 1):
        # Full-window only (interpret parity); skip partial history.
        if j < period - 1:
            m = np.nan
            mi = -1
            continue
        start = j - period + 1
        if np.isnan(m) or mi < start:
            m = np.nan
            mi = -1
            for k in range(start, j + 1):
                v = arr[k]
                if np.isnan(v):
                    continue
                if np.isnan(m) or v > m:
                    m = v
                    mi = k
        else:
            v = arr[j]
            if np.isnan(m):
                if not np.isnan(v):
                    m = v
                    mi = j
            elif (not np.isnan(v)) and v > m:
                m = v
                mi = j
    st[0] = m
    st[1] = float(mi) if mi >= 0 else np.nan
    st[2] = float(i)
    if i < period - 1:
        return np.nan
    return m


@numba.njit(cache=True)
def numba_lowest_inc(arr, period, i, st):
    """Amortized sliding-window min. ``st``: [min_val, min_idx, last_i].

    Matches :func:`numba_lowest` / interpret: NaN until full ``period`` bars.
    """
    period = int(period)
    if period <= 0 or i < 0:
        return np.nan
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
    m = st[0]
    mi = -1 if np.isnan(st[1]) else int(st[1])
    for j in range(last + 1, i + 1):
        if j < period - 1:
            m = np.nan
            mi = -1
            continue
        start = j - period + 1
        if np.isnan(m) or mi < start:
            m = np.nan
            mi = -1
            for k in range(start, j + 1):
                v = arr[k]
                if np.isnan(v):
                    continue
                if np.isnan(m) or v <= m:
                    m = v
                    mi = k
        else:
            v = arr[j]
            if np.isnan(m):
                if not np.isnan(v):
                    m = v
                    mi = j
            elif (not np.isnan(v)) and v < m:
                m = v
                mi = j
    st[0] = m
    st[1] = float(mi) if mi >= 0 else np.nan
    st[2] = float(i)
    if i < period - 1:
        return np.nan
    return m


@numba.njit(cache=True)
def numba_vwma_inc(src, vol, length, i, st):
    """O(1) rolling VWMA. ``st``: [sum_pv, sum_v, last_i]. Matches ``numba_vwma``."""
    length = int(length)
    if length <= 0 or i < 0:
        return np.nan
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
    sp = st[0]
    sv = st[1]
    for j in range(last + 1, i + 1):
        if j < length - 1:
            sp = np.nan
            sv = np.nan
        elif j == length - 1:
            sp = 0.0
            sv = 0.0
            ok = True
            for k in range(length):
                p = src[k]
                v = vol[k]
                if np.isnan(p) or np.isnan(v):
                    ok = False
                    break
                sp += p * v
                sv += v
            if not ok:
                sp = np.nan
                sv = np.nan
        elif np.isnan(sp):
            sp = 0.0
            sv = 0.0
            ok = True
            for k in range(length):
                p = src[j - k]
                v = vol[j - k]
                if np.isnan(p) or np.isnan(v):
                    ok = False
                    break
                sp += p * v
                sv += v
            if not ok:
                sp = np.nan
                sv = np.nan
        else:
            po = src[j - length]
            vo = vol[j - length]
            pn = src[j]
            vn = vol[j]
            if np.isnan(po) or np.isnan(vo) or np.isnan(pn) or np.isnan(vn):
                sp = np.nan
                sv = np.nan
            else:
                sp = sp - po * vo + pn * vn
                sv = sv - vo + vn
    st[0] = sp
    st[1] = sv
    st[2] = float(i)
    if i < length - 1 or np.isnan(sp) or sv == 0.0:
        return np.nan
    return sp / sv


@numba.njit(cache=True)
def numba_stoch_inc(source, high, low, length, i, st):
    """Incremental stochastic %K. ``st``: [hh, hi, ll, li, last_i]."""
    length = int(length)
    if length <= 0 or i < 0:
        return np.nan
    if np.isnan(st[4]):
        last = -1
    else:
        last = int(st[4])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
        st[2] = np.nan
        st[3] = np.nan
    hh = st[0]
    hi = -1 if np.isnan(st[1]) else int(st[1])
    ll = st[2]
    li = -1 if np.isnan(st[3]) else int(st[3])
    for j in range(last + 1, i + 1):
        start = j - length + 1
        start = max(start, 0)
        # high max
        if j == 0 or np.isnan(hh) or hi < start:
            hh = high[start]
            hi = start
            for k in range(start + 1, j + 1):
                v = high[k]
                if v > hh or np.isnan(hh):
                    hh = v
                    hi = k
        else:
            v = high[j]
            if v > hh or np.isnan(hh):
                hh = v
                hi = j
        # low min
        if j == 0 or np.isnan(ll) or li < start:
            ll = low[start]
            li = start
            for k in range(start + 1, j + 1):
                v = low[k]
                if v < ll or np.isnan(ll):
                    ll = v
                    li = k
        else:
            v = low[j]
            if v < ll or np.isnan(ll):
                ll = v
                li = j
    st[0] = hh
    st[1] = float(hi)
    st[2] = ll
    st[3] = float(li)
    st[4] = float(i)
    if i < length - 1:
        return np.nan
    start = i - length + 1
    for k in range(start, i + 1):
        if np.isnan(high[k]) or np.isnan(low[k]):
            return np.nan
    if np.isnan(source[i]) or np.isnan(hh) or np.isnan(ll):
        return np.nan
    if hh == ll:
        return 50.0
    return 100.0 * (source[i] - ll) / (hh - ll)


@numba.njit(cache=True)
def numba_wma_inc(arr, length, i, st):
    """O(1) WMA via running sum + weighted sum. ``st``: [sum, wsum, last_i].

    Weights: oldest=1 … newest=length (matches ``numba_wma``).
    """
    length = int(length)
    if length <= 0 or i < 0:
        return np.nan
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
    s = st[0]
    ws = st[1]
    total_w = length * (length + 1) / 2.0
    for j in range(last + 1, i + 1):
        if j < length - 1:
            s = np.nan
            ws = np.nan
        elif j == length - 1:
            s = 0.0
            ws = 0.0
            ok = True
            for k in range(length):
                v = arr[k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
                ws += v * (k + 1)
            if not ok:
                s = np.nan
                ws = np.nan
        elif np.isnan(s):
            s = 0.0
            ws = 0.0
            ok = True
            for k in range(length):
                v = arr[j - length + 1 + k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
                ws += v * (k + 1)
            if not ok:
                s = np.nan
                ws = np.nan
        else:
            old = arr[j - length]
            new = arr[j]
            if np.isnan(old) or np.isnan(new):
                s = np.nan
                ws = np.nan
            else:
                # Drop oldest (weight 1), demote remaining weights by 1, add new at length
                # ws_new = ws - old*1 - (s - old) + new*length
                # = ws - old - s + old + new*length = ws - s + new*length
                ws = ws - s + new * length
                s = s - old + new
    st[0] = s
    st[1] = ws
    st[2] = float(i)
    if i < length - 1 or np.isnan(ws):
        return np.nan
    return ws / total_w


@numba.njit(cache=True)
def numba_barssince_inc(cond_arr, i, st):
    """O(1) bars-since. ``st``: [last_true_i, last_proc_i]."""
    if i < 0:
        return np.nan
    if np.isnan(st[1]):
        lp = -1
    else:
        lp = int(st[1])
    if i < lp:
        st[0] = np.nan
        lp = -1
    lt = -1 if np.isnan(st[0]) else int(st[0])
    for j in range(lp + 1, i + 1):
        c = cond_arr[j]
        if not (np.isnan(c) or c == 0.0):
            lt = j
    st[0] = float(lt) if lt >= 0 else np.nan
    st[1] = float(i)
    if lt < 0:
        return np.nan
    return float(i - lt)


@numba.njit(cache=True)
def numba_linreg_inc(arr, length, offset, i, st):
    """O(1) rolling linreg. ``st``: [sum_y, sum_xy, last_i]."""
    length = int(length)
    offset = int(offset)
    if length < 2 or i < 0:
        return np.nan
    n = float(length)
    sum_x = n * (n - 1.0) / 2.0
    sum_xx = (n - 1.0) * n * (2.0 * n - 1.0) / 6.0
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
    sy = st[0]
    sxy = st[1]
    for j in range(last + 1, i + 1):
        if j < length - 1:
            sy = np.nan
            sxy = np.nan
        elif j == length - 1:
            sy = 0.0
            sxy = 0.0
            ok = True
            for k in range(length):
                y = arr[k]
                if np.isnan(y):
                    ok = False
                    break
                sy += y
                sxy += float(k) * y
            if not ok:
                sy = np.nan
                sxy = np.nan
        elif np.isnan(sy):
            sy = 0.0
            sxy = 0.0
            ok = True
            base = j - length + 1
            for k in range(length):
                y = arr[base + k]
                if np.isnan(y):
                    ok = False
                    break
                sy += y
                sxy += float(k) * y
            if not ok:
                sy = np.nan
                sxy = np.nan
        else:
            y0 = arr[j - length]
            yn = arr[j]
            if np.isnan(y0) or np.isnan(yn):
                sy = np.nan
                sxy = np.nan
            else:
                sxy = sxy - sy + y0 + yn * (n - 1.0)
                sy = sy - y0 + yn
    st[0] = sy
    st[1] = sxy
    st[2] = float(i)
    if i < length - 1 or np.isnan(sy):
        return np.nan
    denom = n * sum_xx - sum_x * sum_x
    if denom == 0.0:
        return sy / n
    slope = (n * sxy - sum_x * sy) / denom
    intercept = (sy - slope * sum_x) / n
    return intercept + slope * (n - 1.0 - float(offset))


@numba.njit(cache=True)
def numba_sar_inc(high, low, start, increment, maximum, i, st):
    """Incremental Parabolic SAR. ``st``: [sar, ep, af, trend, last_i, seen, l1, l2, h1, h2].

    Reference Pine / TradingView: the first bar seeds (``na`` output), the
    second emits the seed value, from the third on Wilder's step. See
    :func:`numba_sar` for the clamp / reversal ordering.
    """
    if i < 0 or len(high) == 0:
        return np.nan
    if np.isnan(st[4]):
        last = -1
    else:
        last = int(st[4])
    if i < last:
        last = -1
        for k in range(6):
            st[k] = np.nan

    if last < 0:
        st[0] = low[0]
        st[1] = high[0]
        st[2] = start
        st[3] = 1.0
        st[4] = 0.0
        st[5] = 1.0
        st[6] = low[0]
        st[7] = low[0]
        st[8] = high[0]
        st[9] = high[0]
        last = 0
        if i == 0:
            return np.nan
    sar = st[0]
    ep = st[1]
    af = st[2]
    trend = st[3]
    seen = int(st[5])

    for idx in range(last + 1, i + 1):
        hi = high[idx]
        lo = low[idx]
        if seen < 2:
            # Second valid bar emits the seed value itself (no step), but the
            # clamp window still advances so the next step sees it.
            seen = 2
            st[6] = st[7]
            st[7] = lo
            st[8] = st[9]
            st[9] = hi
            st[4] = float(idx)
            st[5] = 2.0
            continue
        prev = sar
        sar = prev + af * (ep - prev)
        if trend > 0.0:
            if hi > ep:
                ep = hi
                af = af + increment
                af = min(af, maximum)
            if lo < sar:
                trend = -1.0
                sar = ep
                ep = lo
                af = start
            else:
                sar = min(sar, st[6], st[7])
        else:
            if lo < ep:
                ep = lo
                af = af + increment
                af = min(af, maximum)
            if hi > sar:
                trend = 1.0
                sar = ep
                ep = hi
                af = start
            else:
                sar = max(sar, st[8], st[9])
        st[6] = st[7]
        st[7] = lo
        st[8] = st[9]
        st[9] = hi
        seen += 1

    st[0] = sar
    st[1] = ep
    st[2] = af
    st[3] = trend
    st[4] = float(i)
    st[5] = float(seen)
    return sar


@numba.njit(cache=True)
def numba_cci_inc(arr, length, i, st):
    """Incremental CCI. ``st``: [sum, last_i].

    Rolling mean is O(1); mean absolute deviation rescans the window (O(length)).
    Matches ``numba_cci``.
    """
    length = int(length)
    if length <= 0 or i < 0:
        return np.nan
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = np.nan
    s = st[0]
    for j in range(last + 1, i + 1):
        if j < length - 1:
            s = np.nan
        elif j == length - 1:
            s = 0.0
            ok = True
            for k in range(length):
                v = arr[k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
            if not ok:
                s = np.nan
        elif np.isnan(s):
            s = 0.0
            ok = True
            for k in range(length):
                v = arr[j - k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
            if not ok:
                s = np.nan
        else:
            old = arr[j - length]
            new = arr[j]
            if np.isnan(old) or np.isnan(new):
                s = np.nan
            else:
                s = s - old + new
    st[0] = s
    st[1] = float(i)
    if i < length - 1 or np.isnan(s):
        return np.nan
    mean = s / length
    md = 0.0
    for j in range(length):
        v = arr[i - j]
        if np.isnan(v):
            return np.nan
        md += abs(v - mean)
    md /= length
    if md == 0.0:
        return 0.0
    return (arr[i] - mean) / (0.015 * md)


@numba.njit(cache=True)
def numba_dev_inc(arr, period, i, st):
    """Incremental mean abs dev from SMA. ``st``: [sum, last_i]. Matches ``numba_dev``."""
    period = int(period)
    if period <= 0 or i < 0:
        return np.nan
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = np.nan
    s = st[0]
    for j in range(last + 1, i + 1):
        if j < period - 1:
            s = np.nan
        elif j == period - 1:
            s = 0.0
            ok = True
            for k in range(period):
                v = arr[k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
            if not ok:
                s = np.nan
        elif np.isnan(s):
            s = 0.0
            ok = True
            for k in range(period):
                v = arr[j - k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
            if not ok:
                s = np.nan
        else:
            old = arr[j - period]
            new = arr[j]
            if np.isnan(old) or np.isnan(new):
                s = np.nan
            else:
                s = s - old + new
    st[0] = s
    st[1] = float(i)
    if i < period - 1 or np.isnan(s):
        return np.nan
    mean = s / period
    md = 0.0
    for j in range(period):
        v = arr[i - j]
        if np.isnan(v):
            return np.nan
        md += abs(v - mean)
    return md / period


@numba.njit(cache=True)
def numba_mfi_inc(high, low, close, vol, length, i, st):
    """O(1) sliding Money Flow Index. ``st``: [pos, neg, last_i]. Matches ``numba_mfi``.

    First value lands at ``i == length - 1`` (``length - 1`` directed samples);
    from ``i == length`` onward the window holds ``length`` pairs.
    """
    length = int(length)
    if length <= 0 or i < 0:
        return np.nan
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
    pos = st[0]
    neg = st[1]

    for j in range(last + 1, i + 1):
        if j < length - 1:
            pos = np.nan
            neg = np.nan
        elif j == length - 1:
            pos = 0.0
            neg = 0.0
            ok = True
            for k in range(1, length):
                tp = (high[k] + low[k] + close[k]) / 3.0
                tp_prev = (high[k - 1] + low[k - 1] + close[k - 1]) / 3.0
                vv = vol[k]
                if np.isnan(tp) or np.isnan(tp_prev) or np.isnan(vv):
                    ok = False
                    break
                mf = tp * vv
                if tp > tp_prev:
                    pos += mf
                elif tp < tp_prev:
                    neg += mf
            if not ok:
                pos = np.nan
                neg = np.nan
        elif np.isnan(pos):
            pos = 0.0
            neg = 0.0
            ok = True
            for k in range(max(1, j - length + 1), j + 1):
                tp = (high[k] + low[k] + close[k]) / 3.0
                tp_prev = (high[k - 1] + low[k - 1] + close[k - 1]) / 3.0
                vv = vol[k]
                if np.isnan(tp) or np.isnan(tp_prev) or np.isnan(vv):
                    ok = False
                    break
                mf = tp * vv
                if tp > tp_prev:
                    pos += mf
                elif tp < tp_prev:
                    neg += mf
            if not ok:
                pos = np.nan
                neg = np.nan
        else:
            if j > length:
                k_old = j - length
                tp = (high[k_old] + low[k_old] + close[k_old]) / 3.0
                tp_prev = (high[k_old - 1] + low[k_old - 1] + close[k_old - 1]) / 3.0
                vv = vol[k_old]
                if np.isnan(tp) or np.isnan(tp_prev) or np.isnan(vv):
                    pos = np.nan
                    neg = np.nan
                else:
                    mf = tp * vv
                    if tp > tp_prev:
                        pos -= mf
                    elif tp < tp_prev:
                        neg -= mf
            if not np.isnan(pos):
                k = j
                tp = (high[k] + low[k] + close[k]) / 3.0
                tp_prev = (high[k - 1] + low[k - 1] + close[k - 1]) / 3.0
                vv = vol[k]
                if np.isnan(tp) or np.isnan(tp_prev) or np.isnan(vv):
                    pos = np.nan
                    neg = np.nan
                else:
                    mf = tp * vv
                    if tp > tp_prev:
                        pos += mf
                    elif tp < tp_prev:
                        neg += mf

    st[0] = pos
    st[1] = neg
    st[2] = float(i)
    if i < length - 1 or np.isnan(pos):
        return np.nan
    if neg == 0.0:
        if pos == 0.0:
            return 50.0
        return 100.0
    ratio = pos / neg
    return 100.0 - (100.0 / (1.0 + ratio))


@numba.njit(cache=True)
def numba_highestbars_inc(arr, length, i, st):
    """Amortized highestbars. ``st``: [max_val, max_idx, last_i].

    Matches :func:`numba_highestbars` / interpret: negative offset, ``nan``
    while ``i+1 < length`` or all-NaN; newest extreme on ties.
    """
    length = int(length)
    if length <= 0 or i < 0:
        return np.nan
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
    m = st[0]
    mi = -1 if np.isnan(st[1]) else int(st[1])
    for j in range(last + 1, i + 1):
        start = j - length + 1
        start = max(start, 0)
        if j == 0 or np.isnan(m) or mi < start:
            m = np.nan
            mi = -1
            for k in range(start, j + 1):
                v = arr[k]
                if np.isnan(v):
                    continue
                # >= → newest wins ties
                if np.isnan(m) or v >= m:
                    m = v
                    mi = k
        else:
            v = arr[j]
            if np.isnan(m):
                if not np.isnan(v):
                    m = v
                    mi = j
            elif (not np.isnan(v)) and v >= m:
                m = v
                mi = j
    st[0] = m
    st[1] = float(mi) if mi >= 0 else np.nan
    st[2] = float(i)
    if i + 1 < length:
        return np.nan
    if np.isnan(m) or mi < 0:
        return np.nan
    return float(-(i - mi))


@numba.njit(cache=True)
def numba_lowestbars_inc(arr, length, i, st):
    """Amortized lowestbars. ``st``: [min_val, min_idx, last_i].

    Matches :func:`numba_lowestbars` / interpret: negative offset, ``nan``
    while ``i+1 < length`` or all-NaN; newest extreme on ties.
    """
    length = int(length)
    if length <= 0 or i < 0:
        return np.nan
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
    m = st[0]
    mi = -1 if np.isnan(st[1]) else int(st[1])
    for j in range(last + 1, i + 1):
        start = j - length + 1
        start = max(start, 0)
        if j == 0 or np.isnan(m) or mi < start:
            m = np.nan
            mi = -1
            for k in range(start, j + 1):
                v = arr[k]
                if np.isnan(v):
                    continue
                if np.isnan(m) or v <= m:
                    m = v
                    mi = k
        else:
            v = arr[j]
            if np.isnan(m):
                if not np.isnan(v):
                    m = v
                    mi = j
            elif (not np.isnan(v)) and v <= m:
                m = v
                mi = j
    st[0] = m
    st[1] = float(mi) if mi >= 0 else np.nan
    st[2] = float(i)
    if i + 1 < length:
        return np.nan
    if np.isnan(m) or mi < 0:
        return np.nan
    return float(-(i - mi))


@numba.njit(cache=True)
def numba_correlation_inc(a, b, period, i, st):
    """O(1) sliding Pearson correlation. ``st``: [sa, sb, saa, sbb, sab, last_i]."""
    period = int(period)
    if period < 2 or i < 0:
        return np.nan
    if np.isnan(st[5]):
        last = -1
    else:
        last = int(st[5])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
        st[2] = np.nan
        st[3] = np.nan
        st[4] = np.nan
    sa = st[0]
    sb = st[1]
    saa = st[2]
    sbb = st[3]
    sab = st[4]
    n = float(period)
    for j in range(last + 1, i + 1):
        if j < period - 1:
            sa = np.nan
            sb = np.nan
            saa = np.nan
            sbb = np.nan
            sab = np.nan
        elif j == period - 1:
            sa = 0.0
            sb = 0.0
            saa = 0.0
            sbb = 0.0
            sab = 0.0
            ok = True
            for k in range(period):
                va = a[k]
                vb = b[k]
                if np.isnan(va) or np.isnan(vb):
                    ok = False
                    break
                sa += va
                sb += vb
                saa += va * va
                sbb += vb * vb
                sab += va * vb
            if not ok:
                sa = np.nan
                sb = np.nan
                saa = np.nan
                sbb = np.nan
                sab = np.nan
        elif np.isnan(sa):
            sa = 0.0
            sb = 0.0
            saa = 0.0
            sbb = 0.0
            sab = 0.0
            ok = True
            for k in range(period):
                va = a[j - k]
                vb = b[j - k]
                if np.isnan(va) or np.isnan(vb):
                    ok = False
                    break
                sa += va
                sb += vb
                saa += va * va
                sbb += vb * vb
                sab += va * vb
            if not ok:
                sa = np.nan
                sb = np.nan
                saa = np.nan
                sbb = np.nan
                sab = np.nan
        else:
            oa = a[j - period]
            ob = b[j - period]
            na_ = a[j]
            nb_ = b[j]
            if np.isnan(oa) or np.isnan(ob) or np.isnan(na_) or np.isnan(nb_):
                sa = np.nan
                sb = np.nan
                saa = np.nan
                sbb = np.nan
                sab = np.nan
            else:
                sa = sa - oa + na_
                sb = sb - ob + nb_
                saa = saa - oa * oa + na_ * na_
                sbb = sbb - ob * ob + nb_ * nb_
                sab = sab - oa * ob + na_ * nb_
    st[0] = sa
    st[1] = sb
    st[2] = saa
    st[3] = sbb
    st[4] = sab
    st[5] = float(i)
    if i < period - 1 or np.isnan(sa):
        return np.nan
    # Centered sums: match two-pass numba_correlation
    num = sab - sa * sb / n
    den_a = saa - sa * sa / n
    den_b = sbb - sb * sb / n
    if den_a <= 0.0 or den_b <= 0.0:
        return np.nan
    return num / np.sqrt(den_a * den_b)


@numba.njit(cache=True)
def numba_rising_inc(arr, length, i, st):
    """O(1) consecutive-rise streak. ``st``: [streak, last_i].

    Matches ``numba_rising``: True iff ``arr`` rose strictly for ``length``
    consecutive steps ending at ``i`` (needs ``i >= length``).
    """
    length = int(length)
    if length <= 0 or i < 0:
        return False
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = 0.0
    streak = 0.0 if np.isnan(st[0]) else st[0]
    for j in range(last + 1, i + 1):
        if j <= 0:
            streak = 0.0
            continue
        a = arr[j]
        b = arr[j - 1]
        if np.isnan(a) or np.isnan(b) or a <= b:
            streak = 0.0
        else:
            streak = streak + 1.0
    st[0] = streak
    st[1] = float(i)
    return i >= length and streak >= float(length)


@numba.njit(cache=True)
def numba_falling_inc(arr, length, i, st):
    """O(1) consecutive-fall streak. ``st``: [streak, last_i].

    Matches ``numba_falling``.
    """
    length = int(length)
    if length <= 0 or i < 0:
        return False
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = 0.0
    streak = 0.0 if np.isnan(st[0]) else st[0]
    for j in range(last + 1, i + 1):
        if j <= 0:
            streak = 0.0
            continue
        a = arr[j]
        b = arr[j - 1]
        if np.isnan(a) or np.isnan(b) or a >= b:
            streak = 0.0
        else:
            streak = streak + 1.0
    st[0] = streak
    st[1] = float(i)
    return i >= length and streak >= float(length)


@numba.njit(cache=True)
def _numba_valuewhen_inc_jit(cond_arr, src_arr, occ, i, st):
    """Amortized-O(1) valuewhen via ring of recent true bar indices.

    ``st`` layout (size >= 3 + occ + 1):
      [n_found, head, last_i, hist_0, ..., hist_occ]
    ``hist`` is a ring of bar indices (write at ``head % cap``).
    Matches ``_numba_valuewhen_jit`` for sequential / gap / rewind bars.
    """
    occ = int(occ)
    if occ < 0 or i < 0:
        return np.nan
    cap = occ + 1
    # Require packed hist after the 3 control slots
    if len(st) < 3 + cap:
        return _numba_valuewhen_jit(cond_arr, src_arr, occ, i)

    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = 0.0
        st[1] = 0.0

    n_found = 0 if np.isnan(st[0]) else int(st[0])
    head = 0 if np.isnan(st[1]) else int(st[1])

    for j in range(last + 1, i + 1):
        c = cond_arr[j]
        if np.isnan(c) or c == 0.0:
            continue
        st[3 + (head % cap)] = float(j)
        head += 1
        if n_found < cap:
            n_found += 1

    st[0] = float(n_found)
    st[1] = float(head)
    st[2] = float(i)

    if n_found <= occ:
        return np.nan
    # occ-th most recent true: head-1-occ
    bar_i = int(st[3 + ((head - 1 - occ) % cap)])
    return src_arr[bar_i]


def numba_valuewhen_inc(cond_arr, src_arr, occ, i, st):
    """Incremental valuewhen; object-dtype cond/src fall back to Python scan."""
    if _is_f64_1d(cond_arr) and _is_f64_1d(src_arr) and _is_f64_1d(st):
        return _numba_valuewhen_inc_jit(cond_arr, src_arr, occ, i, st)
    return numba_valuewhen(cond_arr, src_arr, occ, i)


def _ol_numba_valuewhen_inc(cond_arr, src_arr, occ, i, st):
    def impl(cond_arr, src_arr, occ, i, st):
        return _numba_valuewhen_inc_jit(cond_arr, src_arr, occ, i, st)

    return impl


numba.extending.overload(numba_valuewhen_inc)(_ol_numba_valuewhen_inc)


@numba.njit(cache=True)
def _numba_running_max_inc_jit(arr, i, st):
    """O(1) all-time max of ``arr[0..i]``. ``st``: [max_val, last_i].

    Matches ``numba_highest(arr, i+1, i)`` (NaN ignored when a finite exists).
    """
    if i < 0:
        return np.nan
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = np.nan
    m = st[0]
    for j in range(last + 1, i + 1):
        v = arr[j]
        if np.isnan(m) or (not np.isnan(v) and v > m):
            m = v
    st[0] = m
    st[1] = float(i)
    return m


def _running_ext_py(arr, i, st, *, want_max: bool):
    """Object-array running max/min; never njit ``array(pyobject)``."""
    try:
        idx = int(i)
    except (TypeError, ValueError):
        return np.nan
    if idx < 0:
        return np.nan
    m = np.nan
    last = -1
    try:
        if st is not None and len(st) >= 2:
            m = safe_float(st[0])
            lf = safe_float(st[1])
            last = -1 if lf != lf else int(lf)
    except TypeError:
        m = np.nan
        last = -1
    if idx < last:
        last = -1
        m = np.nan
    try:
        n = len(arr)
    except TypeError:
        return np.nan
    end = min(idx + 1, n)
    start = 0 if last < -1 else last + 1
    start = max(start, 0)
    for j in range(start, end):
        v = safe_float(arr[j])
        if m != m:
            m = v
        elif v == v and ((want_max and v > m) or (not want_max and v < m)):
            m = v
    try:
        if st is not None and len(st) >= 2:
            st[0] = m
            st[1] = float(idx)
    except TypeError:
        pass
    return m


def numba_running_max_inc(arr, i, st):
    """Running max; object-dtype buffers use a Python scan."""
    if _is_f64_1d(arr) and _is_f64_1d(st):
        return _numba_running_max_inc_jit(arr, i, st)
    return _running_ext_py(arr, i, st, want_max=True)


def _ol_numba_running_max_inc(arr, i, st):
    def impl(arr, i, st):
        return _numba_running_max_inc_jit(arr, i, st)

    return impl


numba.extending.overload(numba_running_max_inc)(_ol_numba_running_max_inc)


@numba.njit(cache=True)
def _numba_running_min_inc_jit(arr, i, st):
    """O(1) all-time min of ``arr[0..i]``. ``st``: [min_val, last_i].

    Matches ``numba_lowest(arr, i+1, i)``.
    """
    if i < 0:
        return np.nan
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = np.nan
    m = st[0]
    for j in range(last + 1, i + 1):
        v = arr[j]
        if np.isnan(m) or (not np.isnan(v) and v < m):
            m = v
    st[0] = m
    st[1] = float(i)
    return m


def numba_running_min_inc(arr, i, st):
    """Running min; object-dtype buffers use a Python scan."""
    if _is_f64_1d(arr) and _is_f64_1d(st):
        return _numba_running_min_inc_jit(arr, i, st)
    return _running_ext_py(arr, i, st, want_max=False)


def _ol_numba_running_min_inc(arr, i, st):
    def impl(arr, i, st):
        return _numba_running_min_inc_jit(arr, i, st)

    return impl


numba.extending.overload(numba_running_min_inc)(_ol_numba_running_min_inc)


@numba.njit(cache=True)
def numba_swma(arr, i):
    """Symmetric 4-period WMA: weights 1, 2, 2, 1 over 6 (reference ``ta.swma``).

    O(1) per bar — no sliding state required. Needs ``i >= 3``.
    """
    if i < 3:
        return np.nan
    a = arr[i - 3]
    b = arr[i - 2]
    c = arr[i - 1]
    d = arr[i]
    if np.isnan(a) or np.isnan(b) or np.isnan(c) or np.isnan(d):
        return np.nan
    return (a + 2.0 * b + 2.0 * c + d) / 6.0


@numba.njit(cache=True)
def numba_dema(arr, period, i):
    """Double EMA: ``2*EMA(src) - EMA(EMA(src))`` with SMA seed (matches ``numba_ema``).

    First valid bar is ``i >= 2*period - 2``.
    """
    period = int(period)
    if period <= 0 or i < 2 * period - 2:
        return np.nan
    alpha = 2.0 / (period + 1.0)
    e1 = np.empty(i + 1, dtype=np.float64)
    s = 0.0
    for k in range(period):
        v = arr[k]
        if np.isnan(v):
            return np.nan
        s += v
    e1[period - 1] = s / period
    for j in range(period, i + 1):
        v = arr[j]
        if np.isnan(v):
            return np.nan
        e1[j] = alpha * v + (1.0 - alpha) * e1[j - 1]
    s2 = 0.0
    for k in range(period):
        s2 += e1[period - 1 + k]
    e2 = s2 / period
    for j in range(2 * period - 1, i + 1):
        e2 = alpha * e1[j] + (1.0 - alpha) * e2
    return 2.0 * e1[i] - e2


@numba.njit(cache=True)
def numba_dema_inc(arr, period, i, st, e1_raw):
    """Amortized O(1) DEMA. ``st``: [e1, e2, last_i]; ``e1_raw`` intermediate EMA series.

    Matches ``numba_dema`` (SMA-seed nested EMAs). Catch-up / rewind safe.
    """
    period = int(period)
    if period <= 0 or i < 0:
        return np.nan
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
    alpha = 2.0 / (period + 1.0)
    e1 = st[0]
    e2 = st[1]
    seed2 = 2 * period - 2
    for j in range(last + 1, i + 1):
        if j == period - 1:
            s = 0.0
            ok = True
            for k in range(period):
                v = arr[k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
            e1 = s / period if ok else np.nan
        elif j >= period:
            v = arr[j]
            if np.isnan(v) or np.isnan(e1):
                e1 = np.nan
            else:
                e1 = alpha * v + (1.0 - alpha) * e1
        else:
            e1 = np.nan
        e1_raw[j] = e1

        if j == seed2:
            s2 = 0.0
            ok2 = True
            for k in range(period):
                v = e1_raw[period - 1 + k]
                if np.isnan(v):
                    ok2 = False
                    break
                s2 += v
            e2 = s2 / period if ok2 else np.nan
        elif j > seed2:
            if np.isnan(e1) or np.isnan(e2):
                e2 = np.nan
            else:
                e2 = alpha * e1 + (1.0 - alpha) * e2
        else:
            e2 = np.nan
    st[0] = e1
    st[1] = e2
    st[2] = float(i)
    if i < seed2 or np.isnan(e1) or np.isnan(e2):
        return np.nan
    return 2.0 * e1 - e2


@numba.njit(cache=True)
def numba_tema(arr, period, i):
    """Triple EMA: ``3*e1 - 3*e2 + e3`` with SMA seed (matches ``numba_ema``).

    First valid bar is ``i >= 3*period - 3``.
    """
    period = int(period)
    if period <= 0 or i < 3 * period - 3:
        return np.nan
    alpha = 2.0 / (period + 1.0)
    n = i + 1
    e1 = np.empty(n, dtype=np.float64)
    e2 = np.empty(n, dtype=np.float64)
    s = 0.0
    for k in range(period):
        v = arr[k]
        if np.isnan(v):
            return np.nan
        s += v
    e1[period - 1] = s / period
    for j in range(period, n):
        v = arr[j]
        if np.isnan(v):
            return np.nan
        e1[j] = alpha * v + (1.0 - alpha) * e1[j - 1]
    s2 = 0.0
    for k in range(period):
        s2 += e1[period - 1 + k]
    e2[2 * period - 2] = s2 / period
    for j in range(2 * period - 1, n):
        e2[j] = alpha * e1[j] + (1.0 - alpha) * e2[j - 1]
    s3 = 0.0
    for k in range(period):
        s3 += e2[2 * period - 2 + k]
    e3 = s3 / period
    for j in range(3 * period - 2, n):
        e3 = alpha * e2[j] + (1.0 - alpha) * e3
    return 3.0 * e1[i] - 3.0 * e2[i] + e3


@numba.njit(cache=True)
def numba_tema_inc(arr, period, i, st, e1_raw, e2_raw):
    """Amortized O(1) TEMA. ``st``: [e1, e2, e3, last_i]; two intermediate series.

    Matches ``numba_tema``. Catch-up / rewind safe.
    """
    period = int(period)
    if period <= 0 or i < 0:
        return np.nan
    if np.isnan(st[3]):
        last = -1
    else:
        last = int(st[3])
    if i < last:
        last = -1
        st[0] = np.nan
        st[1] = np.nan
        st[2] = np.nan
    alpha = 2.0 / (period + 1.0)
    e1 = st[0]
    e2 = st[1]
    e3 = st[2]
    seed2 = 2 * period - 2
    seed3 = 3 * period - 3
    for j in range(last + 1, i + 1):
        if j == period - 1:
            s = 0.0
            ok = True
            for k in range(period):
                v = arr[k]
                if np.isnan(v):
                    ok = False
                    break
                s += v
            e1 = s / period if ok else np.nan
        elif j >= period:
            v = arr[j]
            if np.isnan(v) or np.isnan(e1):
                e1 = np.nan
            else:
                e1 = alpha * v + (1.0 - alpha) * e1
        else:
            e1 = np.nan
        e1_raw[j] = e1

        if j == seed2:
            s2 = 0.0
            ok2 = True
            for k in range(period):
                v = e1_raw[period - 1 + k]
                if np.isnan(v):
                    ok2 = False
                    break
                s2 += v
            e2 = s2 / period if ok2 else np.nan
        elif j > seed2:
            if np.isnan(e1) or np.isnan(e2):
                e2 = np.nan
            else:
                e2 = alpha * e1 + (1.0 - alpha) * e2
        else:
            e2 = np.nan
        e2_raw[j] = e2

        if j == seed3:
            s3 = 0.0
            ok3 = True
            for k in range(period):
                v = e2_raw[seed2 + k]
                if np.isnan(v):
                    ok3 = False
                    break
                s3 += v
            e3 = s3 / period if ok3 else np.nan
        elif j > seed3:
            if np.isnan(e2) or np.isnan(e3):
                e3 = np.nan
            else:
                e3 = alpha * e2 + (1.0 - alpha) * e3
        else:
            e3 = np.nan
    st[0] = e1
    st[1] = e2
    st[2] = e3
    st[3] = float(i)
    if i < seed3 or np.isnan(e1) or np.isnan(e2) or np.isnan(e3):
        return np.nan
    return 3.0 * e1 - 3.0 * e2 + e3


# ---------------------------------------------------------------------------
# Round 6: ADX / DMI / Supertrend / ALMA_inc (match current interpret oracle)
# ---------------------------------------------------------------------------


@numba.njit(cache=True)
def _rma_step4(st, base, x, period):
    """One Wilder RMA sample; ``st[base:base+4]`` = [rma, seed_sum, seed_count, phase].

    phase: 0 = not started, 1 = seeding, 2 = seeded.
    Matches interpret ``_rma_state_step`` (skip nan until started; hold on nan).
    """
    period = int(period)
    rma = st[base + 0]
    seed_sum = st[base + 1]
    seed_count = st[base + 2]
    phase = st[base + 3]
    alpha = 1.0 / float(period)

    if phase < 1.5:
        if np.isnan(x):
            st[base + 0] = np.nan
            return np.nan
        if phase < 0.5:
            phase = 1.0
            seed_sum = 0.0
            seed_count = 0.0
        seed_sum = seed_sum + x
        seed_count = seed_count + 1.0
        if seed_count < float(period):
            st[base + 0] = np.nan
            st[base + 1] = seed_sum
            st[base + 2] = seed_count
            st[base + 3] = phase
            return np.nan
        rma = seed_sum / seed_count
        st[base + 0] = rma
        st[base + 1] = 0.0
        st[base + 2] = 0.0
        st[base + 3] = 2.0
        return rma

    if np.isnan(x):
        return rma
    rma = alpha * x + (1.0 - alpha) * rma
    st[base + 0] = rma
    return rma


@numba.njit(cache=True)
def _rma_reset4(st, base):
    st[base + 0] = np.nan
    st[base + 1] = 0.0
    st[base + 2] = 0.0
    st[base + 3] = 0.0


@numba.njit(cache=True)
def _rma_series_full(src, period, n):
    """Full-series Wilder RMA matching interpret ``_rma`` (nan-aware seed)."""
    out = np.empty(n, dtype=np.float64)
    period = int(period)
    if period <= 0 or n <= 0:
        for i in range(n):
            out[i] = np.nan
        return out
    alpha = 1.0 / float(period)
    first_valid = -1
    for i in range(n):
        if not np.isnan(src[i]):
            first_valid = i
            break
    if first_valid < 0:
        for i in range(n):
            out[i] = np.nan
        return out
    for i in range(first_valid):
        out[i] = np.nan
    # seed window [first_valid, first_valid+period); filter nans like full path
    s = 0.0
    cnt = 0
    end = first_valid + period
    if end > n:
        for i in range(first_valid, n):
            out[i] = np.nan
        return out
    for i in range(first_valid, end):
        v = src[i]
        if not np.isnan(v):
            s += v
            cnt += 1
    if cnt == 0:
        for i in range(n):
            out[i] = np.nan
        return out
    current = s / float(cnt)
    for i in range(first_valid, first_valid + period - 1):
        out[i] = np.nan
    seed_idx = first_valid + period - 1
    out[seed_idx] = current
    for i in range(first_valid + period, n):
        v = src[i]
        if np.isnan(v):
            out[i] = current
        else:
            current = alpha * v + (1.0 - alpha) * current
            out[i] = current
    return out


@numba.njit(cache=True)
def numba_adx(high, low, close, period, i):
    """ADX at bar ``i`` matching interpret ``_adx`` / ``_adx_inc_update``.

    nan-first DM; Wilder RMA of TR/+DM/-DM and of DX. Returns 0.0 while
    ``i+1 < period`` or ADX has not seeded yet (not nan).
    """
    period = int(period)
    if period <= 0 or i < 0:
        return 0.0
    n = i + 1
    if n < period:
        return 0.0

    tr = np.empty(n, dtype=np.float64)
    plus_dm = np.empty(n, dtype=np.float64)
    minus_dm = np.empty(n, dtype=np.float64)
    tr[0] = np.nan
    plus_dm[0] = np.nan
    minus_dm[0] = np.nan
    for j in range(1, n):
        hj = high[j]
        lj = low[j]
        pc = close[j - 1]
        tr[j] = max(hj - lj, abs(hj - pc), abs(lj - pc))
        high_diff = hj - high[j - 1]
        low_diff = low[j - 1] - lj
        if high_diff > low_diff and high_diff > 0.0:
            plus_dm[j] = high_diff
        else:
            plus_dm[j] = 0.0
        if low_diff > high_diff and low_diff > 0.0:
            minus_dm[j] = low_diff
        else:
            minus_dm[j] = 0.0

    atr = _rma_series_full(tr, period, n)
    pd = _rma_series_full(plus_dm, period, n)
    md = _rma_series_full(minus_dm, period, n)

    # ATR all-nan → 0.0
    any_atr = False
    for j in range(n):
        if not np.isnan(atr[j]) and atr[j] != 0.0:
            any_atr = True
            break
        if not np.isnan(atr[j]):
            any_atr = True
            break
    if not any_atr:
        return 0.0

    dx = np.empty(n, dtype=np.float64)
    for j in range(n):
        a = atr[j]
        p = pd[j]
        m = md[j]
        if np.isnan(a) or np.isnan(p) or np.isnan(m):
            dx[j] = np.nan
        else:
            plus_di = 100.0 * p / a if a != 0.0 else 0.0
            minus_di = 100.0 * m / a if a != 0.0 else 0.0
            denom = plus_di + minus_di
            if denom == 0.0:
                dx[j] = 0.0
            else:
                dx[j] = 100.0 * abs(plus_di - minus_di) / denom

    adx_s = _rma_series_full(dx, period, n)
    for j in range(n - 1, -1, -1):
        if not np.isnan(adx_s[j]):
            return adx_s[j]
    return 0.0


@numba.njit(cache=True)
def numba_adx_inc(high, low, close, period, i, st):
    """Amortized O(1) ADX. ``st`` length 22:

    [0:4] rma_tr, [4:8] rma_pdm, [8:12] rma_mdm, [12:16] rma_dx,
    [16] prev_h, [17] prev_l, [18] prev_c, [19] n_seen, [20] last_i, [21] value.
    """
    period = int(period)
    if period <= 0 or i < 0:
        return 0.0

    if np.isnan(st[20]):
        last = -1
    else:
        last = int(st[20])
    if i < last:
        last = -1
    if last < 0:
        for b in (0, 4, 8, 12):
            _rma_reset4(st, b)
        st[16] = np.nan
        st[17] = np.nan
        st[18] = np.nan
        st[19] = 0.0
        st[21] = 0.0

    for j in range(last + 1, i + 1):
        hj = high[j]
        lj = low[j]
        cj = close[j]
        prev_h = st[16]
        prev_l = st[17]
        prev_c = st[18]
        st[16] = hj
        st[17] = lj
        st[18] = cj
        st[19] = st[19] + 1.0
        n = int(st[19])

        if np.isnan(prev_c) or np.isnan(prev_h) or np.isnan(prev_l):
            tr = np.nan
            plus_dm = np.nan
            minus_dm = np.nan
        else:
            tr = max(hj - lj, abs(hj - prev_c), abs(lj - prev_c))
            high_diff = hj - prev_h
            low_diff = prev_l - lj
            if high_diff > low_diff and high_diff > 0.0:
                plus_dm = high_diff
            else:
                plus_dm = 0.0
            if low_diff > high_diff and low_diff > 0.0:
                minus_dm = low_diff
            else:
                minus_dm = 0.0

        atr_v = _rma_step4(st, 0, tr, period)
        pd = _rma_step4(st, 4, plus_dm, period)
        md = _rma_step4(st, 8, minus_dm, period)

        if n < period:
            st[21] = 0.0
            continue

        # ATR not seeded yet
        if st[3] < 1.5:
            st[21] = 0.0
            continue

        if np.isnan(atr_v) or np.isnan(pd) or np.isnan(md):
            dx_in = np.nan
        else:
            plus_di = 100.0 * pd / atr_v if atr_v != 0.0 else 0.0
            minus_di = 100.0 * md / atr_v if atr_v != 0.0 else 0.0
            denom = plus_di + minus_di
            if denom == 0.0:
                dx_in = 0.0
            else:
                dx_in = 100.0 * abs(plus_di - minus_di) / denom

        adx_v = _rma_step4(st, 12, dx_in, period)
        if np.isnan(adx_v):
            st[21] = 0.0
        else:
            st[21] = adx_v

    st[20] = float(i)
    return st[21]


@numba.njit(cache=True)
def numba_dmi(high, low, close, di_len, adx_smooth, i):
    """DMI at bar ``i`` → (+DI, -DI, ADX) matching interpret BasicIndicators.

    +DI/-DI use **0-first** DM + RMA(di_len); ADX uses nan-first ``numba_adx``.
    """
    di_len = int(di_len)
    adx_smooth = int(adx_smooth)
    if di_len < 1 or i < 0:
        return np.nan, np.nan, 0.0

    n = i + 1
    tr = np.empty(n, dtype=np.float64)
    plus_dm = np.empty(n, dtype=np.float64)
    minus_dm = np.empty(n, dtype=np.float64)
    tr[0] = np.nan
    plus_dm[0] = 0.0
    minus_dm[0] = 0.0
    for j in range(1, n):
        hj = high[j]
        lj = low[j]
        pc = close[j - 1]
        tr[j] = max(hj - lj, abs(hj - pc), abs(lj - pc))
        high_diff = hj - high[j - 1]
        low_diff = low[j - 1] - lj
        if high_diff > low_diff and high_diff > 0.0:
            plus_dm[j] = high_diff
        else:
            plus_dm[j] = 0.0
        if low_diff > high_diff and low_diff > 0.0:
            minus_dm[j] = low_diff
        else:
            minus_dm[j] = 0.0

    atr = _rma_series_full(tr, di_len, n)
    pd = _rma_series_full(plus_dm, di_len, n)
    md = _rma_series_full(minus_dm, di_len, n)
    a = atr[i]
    p = pd[i]
    m = md[i]
    if np.isnan(a) or np.isnan(p) or np.isnan(m):
        plus_di = np.nan
        minus_di = np.nan
    elif a == 0.0:
        plus_di = 0.0
        minus_di = 0.0
    else:
        plus_di = 100.0 * p / a
        minus_di = 100.0 * m / a

    adx = numba_adx(high, low, close, adx_smooth, i)
    return plus_di, minus_di, adx


@numba.njit(cache=True)
def numba_dmi_inc(high, low, close, di_len, adx_smooth, i, st):
    """Amortized DMI. ``st`` length 40:

    [0:22] ADX sub-state (same layout as ``numba_adx_inc``),
    [22:26] DI rma_tr, [26:30] DI rma_pdm, [30:34] DI rma_mdm,
    [34] DI prev_h, [35] DI prev_l, [36] DI prev_c,
    [37] last_i, [38] plus_di, [39] minus_di.
    """
    di_len = int(di_len)
    adx_smooth = int(adx_smooth)
    if di_len < 1 or i < 0:
        return np.nan, np.nan, 0.0

    if np.isnan(st[37]):
        last = -1
    else:
        last = int(st[37])
    if i < last:
        last = -1
    if last < 0:
        for b in (0, 4, 8, 12, 22, 26, 30):
            _rma_reset4(st, b)
        st[16] = np.nan
        st[17] = np.nan
        st[18] = np.nan
        st[19] = 0.0
        st[20] = np.nan
        st[21] = 0.0
        st[34] = np.nan
        st[35] = np.nan
        st[36] = np.nan
        st[38] = np.nan
        st[39] = np.nan

    for j in range(last + 1, i + 1):
        hj = high[j]
        lj = low[j]
        cj = close[j]

        # --- DI path (0-first DM) ---
        prev_h = st[34]
        prev_l = st[35]
        prev_c = st[36]
        st[34] = hj
        st[35] = lj
        st[36] = cj
        if np.isnan(prev_h) or np.isnan(prev_l) or np.isnan(prev_c):
            tr = np.nan
            plus_dm = 0.0
            minus_dm = 0.0
        else:
            tr = max(hj - lj, abs(hj - prev_c), abs(lj - prev_c))
            high_diff = hj - prev_h
            low_diff = prev_l - lj
            if high_diff > low_diff and high_diff > 0.0:
                plus_dm = high_diff
            else:
                plus_dm = 0.0
            if low_diff > high_diff and low_diff > 0.0:
                minus_dm = low_diff
            else:
                minus_dm = 0.0

        atr_v = _rma_step4(st, 22, tr, di_len)
        pd = _rma_step4(st, 26, plus_dm, di_len)
        md = _rma_step4(st, 30, minus_dm, di_len)

        if np.isnan(atr_v) or np.isnan(pd) or np.isnan(md):
            if np.isnan(atr_v):
                plus_di = np.nan
                minus_di = np.nan
            elif atr_v == 0.0:
                plus_di = 0.0
                minus_di = 0.0
            else:
                pd_f = 0.0 if np.isnan(pd) else pd
                md_f = 0.0 if np.isnan(md) else md
                plus_di = 100.0 * pd_f / atr_v
                minus_di = 100.0 * md_f / atr_v
        elif atr_v == 0.0:
            plus_di = 0.0
            minus_di = 0.0
        else:
            plus_di = 100.0 * pd / atr_v
            minus_di = 100.0 * md / atr_v

        st[38] = plus_di
        st[39] = minus_di

        # --- ADX path (nan-first) — mirror numba_adx_inc one bar ---
        prev_h2 = st[16]
        prev_l2 = st[17]
        prev_c2 = st[18]
        st[16] = hj
        st[17] = lj
        st[18] = cj
        st[19] = st[19] + 1.0
        n = int(st[19])

        if np.isnan(prev_c2) or np.isnan(prev_h2) or np.isnan(prev_l2):
            tr2 = np.nan
            pdm2 = np.nan
            mdm2 = np.nan
        else:
            tr2 = max(hj - lj, abs(hj - prev_c2), abs(lj - prev_c2))
            high_diff2 = hj - prev_h2
            low_diff2 = prev_l2 - lj
            if high_diff2 > low_diff2 and high_diff2 > 0.0:
                pdm2 = high_diff2
            else:
                pdm2 = 0.0
            if low_diff2 > high_diff2 and low_diff2 > 0.0:
                mdm2 = low_diff2
            else:
                mdm2 = 0.0

        atr2 = _rma_step4(st, 0, tr2, adx_smooth)
        pd2 = _rma_step4(st, 4, pdm2, adx_smooth)
        md2 = _rma_step4(st, 8, mdm2, adx_smooth)

        if n < adx_smooth:
            st[21] = 0.0
        elif st[3] < 1.5:
            st[21] = 0.0
        else:
            if np.isnan(atr2) or np.isnan(pd2) or np.isnan(md2):
                dx_in = np.nan
            else:
                pdi = 100.0 * pd2 / atr2 if atr2 != 0.0 else 0.0
                mdi = 100.0 * md2 / atr2 if atr2 != 0.0 else 0.0
                denom = pdi + mdi
                if denom == 0.0:
                    dx_in = 0.0
                else:
                    dx_in = 100.0 * abs(pdi - mdi) / denom
            adx_v = _rma_step4(st, 12, dx_in, adx_smooth)
            if np.isnan(adx_v):
                st[21] = 0.0
            else:
                st[21] = adx_v

    st[20] = float(i)
    st[37] = float(i)
    return st[38], st[39], st[21]


@numba.njit(cache=True)
def numba_supertrend(high, low, close, factor, atr_period, i):
    """Simplified Supertrend matching interpret ``_supertrend`` (not TV ratchet).

    ``mid=(H+L)/2``; ``dir=-1`` if ``close>=mid`` else ``+1``;
    band = lower (up) / upper (down) = ``mid ± factor·ATR``.
    ATR via ``numba_atr``; nan ATR → 0.0 (warmup ``st == mid``).
    """
    atr_period = int(atr_period)
    atr_v = numba_atr(high, low, close, atr_period, i)
    if np.isnan(atr_v):
        atr_v = 0.0
    mid = (high[i] + low[i]) * 0.5
    upper = mid + factor * atr_v
    lower = mid - factor * atr_v
    if close[i] >= mid:
        direction = -1.0
        return lower, direction
    direction = 1.0
    return upper, direction


@numba.njit(cache=True)
def numba_supertrend_inc(high, low, close, factor, atr_period, i, st):
    """Incremental Supertrend. Same simplified mid±factor·ATR as ``numba_supertrend``.

    ``st`` length 2 — shared with ``numba_atr_inc``. Nan ATR → 0.0.
    """
    atr_period = int(atr_period)
    atr_v = numba_atr_inc(high, low, close, atr_period, i, st)
    if np.isnan(atr_v):
        atr_v = 0.0
    mid = (high[i] + low[i]) * 0.5
    upper = mid + factor * atr_v
    lower = mid - factor * atr_v
    if close[i] >= mid:
        return lower, -1.0
    return upper, 1.0


@numba.njit(cache=True)
def numba_alma_inc(arr, length, offset, sigma, i, st):
    """ALMA with one-time Gaussian weight precompute in ``st``.

    ``st`` layout (length L = int(length)):
    [0] wsum, [1] last_i, [2 .. 1+L] weights for k=0..L-1 (oldest→newest).
    Requires ``len(st) >= 2 + L``. Matches ``numba_alma`` / interpret ALMA.
    """
    length = int(length)
    if length <= 0 or i < 0:
        return np.nan
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1

    # (re)build weights when uninitialized (wsum nan) or after rewind
    if np.isnan(st[0]) or last < 0:
        if sigma == 0.0:
            st[0] = np.nan
            st[1] = float(i)
            return np.nan
        m = offset * (length - 1)
        s = length / sigma
        s2 = 2.0 * s * s
        wsum = 0.0
        for k in range(length):
            d = float(k) - m
            w = np.exp(-(d * d) / s2)
            st[2 + k] = w
            wsum += w
        st[0] = wsum

    if i < length - 1:
        st[1] = float(i)
        return np.nan

    wsum = st[0]
    if wsum == 0.0 or np.isnan(wsum):
        st[1] = float(i)
        return np.nan

    total = 0.0
    for k in range(length):
        v = arr[i - length + 1 + k]
        if np.isnan(v):
            st[1] = float(i)
            return np.nan
        total += v * st[2 + k]
    st[1] = float(i)
    return total / wsum


@numba.njit(cache=True)
def numba_median(arr, length, i):
    """Rolling median of last ``length`` bars ending at ``i``.

    Matches interpret ``_median`` / ``statistics.median`` on non-nan window
    samples: odd count → middle; even → mean of two middle. Warm-up /
    empty valid set → nan.
    """
    length = int(length)
    if length <= 0 or i < length - 1:
        return np.nan
    window = np.empty(length, dtype=np.float64)
    count = 0
    for j in range(length):
        v = arr[i - j]
        if not np.isnan(v):
            window[count] = v
            count += 1
    if count == 0:
        return np.nan
    # insertion sort first ``count`` elements
    for a in range(1, count):
        key = window[a]
        b = a - 1
        while b >= 0 and window[b] > key:
            window[b + 1] = window[b]
            b -= 1
        window[b + 1] = key
    if count % 2 == 1:
        return window[count // 2]
    mid = count // 2
    return 0.5 * (window[mid - 1] + window[mid])


@numba.njit(cache=False)
def numba_median_inc(arr, length, i, st):
    """Rolling median using preallocated *st* (no per-bar ``np.empty``).

    *st* must have length ``>= length``. Same last-value contract as
    :func:`numba_median` / interpret ``_median_inc_update``.
    """
    length = int(length)
    if length <= 0 or i < length - 1:
        return np.nan
    if len(st) < length:
        return numba_median(arr, length, i)
    count = 0
    for j in range(length):
        v = arr[i - j]
        if not np.isnan(v):
            st[count] = v
            count += 1
    if count == 0:
        return np.nan
    for a in range(1, count):
        key = st[a]
        b = a - 1
        while b >= 0 and st[b] > key:
            st[b + 1] = st[b]
            b -= 1
        st[b + 1] = key
    if count % 2 == 1:
        return st[count // 2]
    mid = count // 2
    return 0.5 * (st[mid - 1] + st[mid])


@numba.njit(cache=True)
def numba_wpr(high, low, close, period, i):
    """Williams %R at bar ``i`` (reference ``ta.wpr``).

    Matches interpret ``_wpr``: warm-up / non-positive period → 0.0;
    flat high/low range → 0.0; else ``-100 * (HH - close) / (HH - LL)``.
    """
    period = int(period)
    if period <= 0 or i < period - 1:
        return 0.0
    hh = high[i]
    ll = low[i]
    for j in range(1, period):
        h = high[i - j]
        l_ = low[i - j]
        hh = max(hh, h)
        ll = min(ll, l_)
    c = close[i]
    if hh == ll:
        return 0.0
    return -100.0 * (hh - c) / (hh - ll)


@numba.njit(cache=True)
def _numba_uo_avg(high, low, close, length, i):
    """Buying-pressure / true-range average over ``length`` bars ending at ``i``.

    Williams true range: ``max(high, prev_close) - min(low, prev_close)``.
    Returns NaN when the window is short, contains NaN, or true-range sum is 0.
    """
    length = int(length)
    if length <= 0 or i < length:
        return np.nan
    bp = 0.0
    tr = 0.0
    start = i - length + 1
    for j in range(start, i + 1):
        prev = close[j - 1]
        h = high[j]
        l_ = low[j]
        c = close[j]
        if np.isnan(prev) or np.isnan(h) or np.isnan(l_) or np.isnan(c):
            return np.nan
        low_ref = l_ if l_ < prev else prev
        high_ref = h if h > prev else prev
        bp += c - low_ref
        tr += high_ref - low_ref
    if tr == 0.0:
        return np.nan
    return bp / tr


@numba.njit(cache=True)
def numba_uo(high, low, close, len1, len2, len3, i):
    """Ultimate Oscillator at bar ``i`` (reference ``ta.uo``).

    ``100 * (4*avg(len1) + 2*avg(len2) + avg(len3)) / 7``. Warm-up is NaN
    until the longest window has a previous close.
    """
    len1 = int(len1)
    len2 = int(len2)
    len3 = int(len3)
    if len1 <= 0 or len2 <= 0 or len3 <= 0:
        return np.nan
    a1 = _numba_uo_avg(high, low, close, len1, i)
    a2 = _numba_uo_avg(high, low, close, len2, i)
    a3 = _numba_uo_avg(high, low, close, len3, i)
    if np.isnan(a1) or np.isnan(a2) or np.isnan(a3):
        return np.nan
    return 100.0 * (4.0 * a1 + 2.0 * a2 + a3) / 7.0


@numba.njit(cache=True)
def numba_cmo(arr, length, i):
    """Chande Momentum Oscillator over ``length`` changes ending at ``i``.

    Matches interpret ``_builtin_ta_cmo``: needs ``length+1`` samples
    (``i >= length``); sums up/down moves; zero denom → 0.0.
    """
    length = int(length)
    if length <= 0 or i < length:
        return np.nan
    up = 0.0
    down = 0.0
    # length diffs over window arr[i-length] .. arr[i]
    for j in range(i - length + 1, i + 1):
        a = arr[j - 1]
        b = arr[j]
        if np.isnan(a) or np.isnan(b):
            continue
        diff = b - a
        if diff > 0.0:
            up += diff
        else:
            down += -diff
    denom = up + down
    if denom == 0.0:
        return 0.0
    return 100.0 * (up - down) / denom


@numba.njit(cache=False)
def numba_cmo_inc(arr, length, i, st):
    """Incremental CMO; *st* is ``[up, down, last_i]``.

    If *st* did not come from bar ``i-1`` (first call, gap, or nopython
    state not persisting), seed from a full-window scan so last-value stays
    correct. Matches :func:`numba_cmo` / interpret ``_cmo_inc_update``.
    """
    length = int(length)
    if length <= 0 or i < length:
        return np.nan
    if len(st) < 3:
        return numba_cmo(arr, length, i)

    last_i = st[2]
    need_seed = last_i != last_i or int(last_i) != i - 1
    if need_seed:
        up = 0.0
        down = 0.0
        for j in range(i - length + 1, i + 1):
            a = arr[j - 1]
            b = arr[j]
            if np.isnan(a) or np.isnan(b):
                continue
            diff = b - a
            if diff > 0.0:
                up += diff
            else:
                down += -diff
        st[0] = up
        st[1] = down
        st[2] = float(i)
        denom = up + down
        if denom == 0.0:
            return 0.0
        return 100.0 * (up - down) / denom

    up = st[0]
    down = st[1]
    a0 = arr[i - length - 1]
    b0 = arr[i - length]
    if not (np.isnan(a0) or np.isnan(b0)):
        old = b0 - a0
        if old > 0.0:
            up -= old
        else:
            down -= -old
    a1 = arr[i - 1]
    b1 = arr[i]
    if not (np.isnan(a1) or np.isnan(b1)):
        new = b1 - a1
        if new > 0.0:
            up += new
        else:
            down += -new
    st[0] = up
    st[1] = down
    st[2] = float(i)
    denom = up + down
    if denom == 0.0:
        return 0.0
    return 100.0 * (up - down) / denom


@numba.njit(cache=True)
def numba_bbw(arr, period, mult, i):
    """Bollinger Band Width: ``(upper - lower) / middle``.

    Matches interpret ``_builtin_ta_bbw`` (zero / nan middle → nan).
    ``numba_bb`` returns ``(middle, upper, lower)``.
    """
    mid, upper, lower = numba_bb(arr, period, mult, i)
    if np.isnan(mid) or mid == 0.0:
        return np.nan
    return (upper - lower) / mid


@numba.njit(cache=True)
def numba_bbw_inc(arr, period, mult, i, st):
    """Incremental BBW. ``st`` shared with ``numba_bb_inc`` (sum/sumsq/last_i)."""
    mid, upper, lower = numba_bb_inc(arr, period, mult, i, st)
    if np.isnan(mid) or mid == 0.0:
        return np.nan
    return (upper - lower) / mid


@numba.njit(cache=True)
def _kama_sc(arr, j, length, fast, slow):
    """Kaufman smoothing constant at bar ``j``; NaN window → nan."""
    oldest = arr[j - length]
    newest = arr[j]
    if np.isnan(oldest) or np.isnan(newest):
        return np.nan
    change = abs(newest - oldest)
    vol = 0.0
    for k in range(length):
        a = arr[j - k - 1]
        b = arr[j - k]
        if np.isnan(a) or np.isnan(b):
            return np.nan
        vol += abs(b - a)
    if vol != 0.0:
        efficiency = change / vol
        fastest = 2.0 / (fast + 1.0)
        slowest = 2.0 / (slow + 1.0)
        smoothing = efficiency * (fastest - slowest) + slowest
        return smoothing * smoothing
    return (2.0 / (slow + 1.0)) ** 2


@numba.njit(cache=True)
def numba_kama(arr, length, fast, slow, i):
    """Kaufman's AMA at bar ``i``.

    Matches interpret ``_builtin_ta_kama`` / ``_kama_inc_update``: seed at
    index ``length-1`` (output still na); first value at ``i == length``.
    """
    length = int(length)
    fast = int(fast)
    slow = int(slow)
    if length < 1 or i < length:
        return np.nan
    seed = arr[length - 1]
    if np.isnan(seed):
        return np.nan
    kama = seed
    out = np.nan
    for j in range(length, i + 1):
        sc = _kama_sc(arr, j, length, float(fast), float(slow))
        x = arr[j]
        if np.isnan(sc) or np.isnan(x):
            out = np.nan
            continue
        kama = kama + sc * (x - kama)
        out = kama
    return out


@numba.njit(cache=True)
def numba_kama_inc(arr, length, fast, slow, i, st):
    """Incremental KAMA. ``st``: [kama, last_i, seeded].

    Catch-up / rewind safe. NaN current or window holds prior kama and
    returns nan (no na→0). Matches ``numba_kama`` on all-finite series.
    """
    length = int(length)
    fast = int(fast)
    slow = int(slow)
    if length < 1 or i < 0:
        return np.nan
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = np.nan
        st[2] = 0.0
    kama = st[0]
    seeded = st[2] >= 0.5
    out = np.nan
    for j in range(last + 1, i + 1):
        if j < length - 1:
            out = np.nan
            continue
        x = arr[j]
        if j == length - 1:
            if np.isnan(x):
                seeded = False
                out = np.nan
            else:
                kama = x
                seeded = True
                out = np.nan
            continue
        if not seeded:
            if not np.isnan(x):
                kama = x
                seeded = True
            out = np.nan
            continue
        sc = _kama_sc(arr, j, length, float(fast), float(slow))
        if np.isnan(sc) or np.isnan(x) or np.isnan(kama):
            out = np.nan
            continue
        kama = kama + sc * (x - kama)
        out = kama
    st[0] = kama
    st[1] = float(i)
    st[2] = 1.0 if seeded else 0.0
    return out


@numba.njit(cache=True)
def _simple_rsi_at(arr, t, rsi_len):
    """Non-Wilder RSI over ``arr[t-rsi_len+1 : t+1]`` (interpret StochRSI)."""
    start = t - rsi_len + 1
    if start < 0:
        return np.nan
    gains = 0.0
    losses = 0.0
    prev = arr[start]
    if np.isnan(prev):
        return np.nan
    for j in range(start + 1, t + 1):
        cur = arr[j]
        if np.isnan(cur):
            return np.nan
        d = cur - prev
        if d > 0.0:
            gains += d
        else:
            losses += -d
        prev = cur
    avg_gain = gains / rsi_len
    avg_loss = losses / rsi_len
    if avg_loss != 0.0:
        rs = avg_gain / avg_loss
    else:
        rs = 100.0
    return 100.0 - (100.0 / (1.0 + rs))


@numba.njit(cache=True)
def numba_stochrsi(arr, rsi_len, stoch_len, i):
    """StochRSI + 0.33/0.67 signal at bar ``i``.

    Matches interpret ``_stochrsi_inc_update`` (simple RSI, not Wilder).
    First output at ``i == rsi_len + stoch_len - 1``.
    """
    rsi_len = int(rsi_len)
    stoch_len = int(stoch_len)
    if rsi_len < 1 or stoch_len < 1 or i < rsi_len + stoch_len - 1:
        return np.nan, np.nan
    rsi_buf = np.empty(stoch_len, dtype=np.float64)
    n_rsi = 0
    signal = np.nan
    sr = np.nan
    have_sig = False
    for t in range(rsi_len, i + 1):
        rsi_val = _simple_rsi_at(arr, t, rsi_len)
        if np.isnan(rsi_val):
            return np.nan, np.nan
        if n_rsi < stoch_len:
            rsi_buf[n_rsi] = rsi_val
            n_rsi += 1
        else:
            for k in range(stoch_len - 1):
                rsi_buf[k] = rsi_buf[k + 1]
            rsi_buf[stoch_len - 1] = rsi_val
        if n_rsi < stoch_len:
            continue
        rsi_high = rsi_buf[0]
        rsi_low = rsi_buf[0]
        for k in range(1, stoch_len):
            v = rsi_buf[k]
            rsi_high = max(rsi_high, v)
            rsi_low = min(rsi_low, v)
        span = rsi_high - rsi_low
        if span == 0.0:
            sr = 0.0
        else:
            sr = (rsi_val - rsi_low) / span * 100.0
        if not have_sig:
            signal = sr
            have_sig = True
        else:
            signal = 0.33 * sr + 0.67 * signal
    return sr, signal


@numba.njit(cache=True)
def numba_stochrsi_inc(arr, rsi_len, stoch_len, i, st):
    """Incremental StochRSI.

    ``st`` layout (need ``3 + stoch_len``):
    [0] signal, [1] last_i, [2] n_rsi, [3 .. 2+stoch_len] RSI ring (oldest first).
    """
    rsi_len = int(rsi_len)
    stoch_len = int(stoch_len)
    if rsi_len < 1 or stoch_len < 1 or i < 0:
        return np.nan, np.nan
    if np.isnan(st[1]):
        last = -1
    else:
        last = int(st[1])
    if i < last:
        last = -1
        st[0] = np.nan
        st[2] = 0.0
    signal = st[0]
    n_rsi = 0 if np.isnan(st[2]) else int(st[2])
    have_sig = not np.isnan(signal)
    sr = np.nan
    for t in range(last + 1, i + 1):
        if t < rsi_len:
            sr = np.nan
            continue
        rsi_val = _simple_rsi_at(arr, t, rsi_len)
        if np.isnan(rsi_val):
            sr = np.nan
            continue
        if n_rsi < stoch_len:
            st[3 + n_rsi] = rsi_val
            n_rsi += 1
        else:
            for k in range(stoch_len - 1):
                st[3 + k] = st[4 + k]
            st[2 + stoch_len] = rsi_val
        if n_rsi < stoch_len:
            sr = np.nan
            continue
        rsi_high = st[3]
        rsi_low = st[3]
        for k in range(1, stoch_len):
            v = st[3 + k]
            rsi_high = max(rsi_high, v)
            rsi_low = min(rsi_low, v)
        span = rsi_high - rsi_low
        if span == 0.0:
            sr = 0.0
        else:
            sr = (rsi_val - rsi_low) / span * 100.0
        if not have_sig:
            signal = sr
            have_sig = True
        else:
            signal = 0.33 * sr + 0.67 * signal
    st[0] = signal
    st[1] = float(i)
    st[2] = float(n_rsi)
    if not have_sig:
        return np.nan, np.nan
    return sr, signal


@numba.njit(cache=True)
def _cmf_mf(high, low, close, vol, j):
    """One-bar CMF money-flow contribution ``(clv * volume, volume)``."""
    h = high[j]
    l_ = low[j]
    c = close[j]
    v = vol[j]
    if np.isnan(h) or np.isnan(l_) or np.isnan(c):
        return np.nan, np.nan
    vv = 0.0 if np.isnan(v) else v
    rng = h - l_
    if rng == 0.0:
        clv = 0.0
    else:
        clv = ((c - l_) - (h - c)) / rng
    return clv * vv, vv


@numba.njit(cache=True)
def numba_cmf(high, low, close, vol, period, i):
    """Chaikin Money Flow at bar ``i``.

    Matches interpret ``_cmf``: partial windows from bar 0; zero volume → 0.0.
    """
    period = int(period)
    if period <= 0 or i < 0:
        return np.nan
    start = i - period + 1
    start = max(start, 0)
    clv_sum = 0.0
    vol_sum = 0.0
    for j in range(start, i + 1):
        mf, vv = _cmf_mf(high, low, close, vol, j)
        if np.isnan(mf):
            continue
        clv_sum += mf
        vol_sum += vv
    if vol_sum > 0.0:
        return clv_sum / vol_sum
    return 0.0


@numba.njit(cache=True)
def numba_cmf_inc(high, low, close, vol, period, i, st):
    """Incremental CMF. ``st``: [clv_vol_sum, vol_sum, last_i]."""
    period = int(period)
    if period <= 0 or i < 0:
        return np.nan
    if np.isnan(st[2]):
        last = -1
    else:
        last = int(st[2])
    if i < last:
        last = -1
        st[0] = 0.0
        st[1] = 0.0
    s = 0.0 if np.isnan(st[0]) or last < 0 else st[0]
    vs = 0.0 if np.isnan(st[1]) or last < 0 else st[1]
    for j in range(last + 1, i + 1):
        drop = j - period
        if drop >= 0:
            mf, vv = _cmf_mf(high, low, close, vol, drop)
            if not np.isnan(mf):
                s -= mf
                vs -= vv
        mf, vv = _cmf_mf(high, low, close, vol, j)
        if not np.isnan(mf):
            s += mf
            vs += vv
    st[0] = s
    st[1] = vs
    st[2] = float(i)
    if vs > 0.0:
        return s / vs
    return 0.0


@numba.njit(cache=True)
def numba_wad(high, low, close, vol, i):
    """Williams A/D at bar ``i``. Bar 0 is 0; nan volume counts as 0."""
    if i < 0:
        return np.nan
    wad = 0.0
    if i == 0:
        return 0.0
    for j in range(1, i + 1):
        c = close[j]
        pc = close[j - 1]
        v = vol[j]
        if np.isnan(v):
            v = 0.0
        if c > pc:
            wad += v * (c - low[j])
        elif c < pc:
            wad -= v * (high[j] - c)
    return wad


@numba.njit(cache=True)
def numba_iii(high, low, close, i):
    """Intraday Intensity Index at bar ``i``: ``(2*c-h-l)/(h-l)``; range 0 → 0.0."""
    if i < 0:
        return np.nan
    h = high[i]
    l_ = low[i]
    c = close[i]
    rng = h - l_
    if rng == 0.0:
        return 0.0
    return (2.0 * c - h - l_) / rng


@numba.njit(cache=True)
def numba_wvad(high, low, close, vol, period, i):
    """Williams Volume A/D: ``wad[i] / sum(vol window)``; 0 if vol_sum == 0."""
    period = int(period)
    if i < 0:
        return np.nan
    if period <= 0:
        return 0.0
    wad = numba_wad(high, low, close, vol, i)
    start = i - period + 1
    start = max(start, 0)
    vol_sum = 0.0
    for j in range(start, i + 1):
        v = vol[j]
        if not np.isnan(v):
            vol_sum += v
    if vol_sum == 0.0:
        return 0.0
    return wad / vol_sum


def array_covariance(a, b, third=True):
    """Pine ``array.covariance``. Default biased (population, divide by n).

    A bool third argument is ``biased``. An int third argument is the legacy
    trailing length. ``na`` inputs and ``n < 2`` return ``na``.
    """
    if a is None or b is None:
        return np.nan
    if isinstance(a, (float, np.floating)) and a != a:
        return np.nan
    if isinstance(b, (float, np.floating)) and b != b:
        return np.nan
    biased = True
    length = None
    if isinstance(third, bool):
        biased = third
    elif isinstance(third, (int, float, np.integer, np.floating)):
        if isinstance(third, (float, np.floating)) and third != third:
            return np.nan
        length = int(third)
    else:
        biased = bool(third)

    def _nums(seq):
        try:
            items = list(seq)
        except TypeError:
            return None
        out = []
        for item in items:
            if item is None:
                continue
            if isinstance(item, bool):
                out.append(float(item))
                continue
            if isinstance(item, (int, float, np.integer, np.floating)):
                out.append(float(item))
                continue
            try:
                fv = float(item)
            except (TypeError, ValueError):
                continue
            if fv == fv:
                out.append(fv)
        return out

    n1 = _nums(a)
    n2 = _nums(b)
    if n1 is None or n2 is None:
        return np.nan
    if length is not None:
        if length < 2 or len(n1) < length or len(n2) < length:
            return np.nan
        n1 = n1[-length:]
        n2 = n2[-length:]
    n = min(len(n1), len(n2))
    if n < 2:
        return np.nan
    n1 = n1[:n]
    n2 = n2[:n]
    mean1 = sum(n1) / n
    mean2 = sum(n2) / n
    if mean1 != mean1 or mean2 != mean2:
        return np.nan
    numer = 0.0
    for x, y in zip(n1, n2, strict=True):
        numer += (x - mean1) * (y - mean2)
    denom = n if biased else (n - 1)
    if denom <= 0:
        return np.nan
    return numer / denom


def array_range(arr):
    """Pine ``array.range(id)`` — max - min of numeric elements; empty → na.

    Not Python ``range`` / ``list(range(...))``. Used by compile object-mode
    so ``float_range / n`` never becomes ``list / int``.
    """
    if arr is None:
        return np.nan
    if not isinstance(arr, (list, tuple, np.ndarray)) and not hasattr(arr, "__iter__"):
        return np.nan
    if isinstance(arr, (float, int, np.floating, np.integer, bool)):
        return np.nan
    lo = safe_min(arr)
    hi = safe_max(arr)
    if lo != lo or hi != hi:  # NaN
        return np.nan
    return hi - lo


def _array_finite_nums(arr):
    """Finite numeric elements of *arr*; bad input → []."""
    nums = []
    if arr is None:
        return nums
    try:
        seq = list(arr)
    except TypeError:
        return nums
    for x in seq:
        f = safe_float(x)
        if f == f:
            nums.append(f)
    return nums


def array_abs(arr):
    """Pine ``array.abs`` — elementwise abs; na stays na."""
    if arr is None:
        return []
    try:
        seq = list(arr)
    except TypeError:
        return []
    out = []
    for x in seq:
        if x is None:
            out.append(np.nan)
            continue
        try:
            if x != x:
                out.append(np.nan)
                continue
            out.append(abs(x))
        except (TypeError, ValueError):
            f = safe_float(x)
            out.append(abs(f) if f == f else np.nan)
    return out


def array_every(arr, predicate=None):
    """Unary: all truthy. Binary: all(predicate(x)). Non-callable pred → unary."""
    if arr is None:
        return False
    try:
        seq = list(arr)
    except TypeError:
        return False
    if not callable(predicate):
        return all(bool(x) and x == x for x in seq)
    return all(predicate(x) for x in seq)


def array_some(arr, predicate=None):
    """Unary: any truthy. Binary: any(predicate(x)). Non-callable pred → unary."""
    if arr is None:
        return False
    try:
        seq = list(arr)
    except TypeError:
        return False
    if not callable(predicate):
        return any(bool(x) and x == x for x in seq)
    return any(predicate(x) for x in seq)


def array_percentile_linear_interpolation(arr, percentile):
    """Sort finite nums, ``h=(p/100)*(n-1)``, linear interpolate. Empty → nan."""
    nums = _array_finite_nums(arr)
    if not nums:
        return np.nan
    try:
        p = float(percentile)
    except (TypeError, ValueError):
        return np.nan
    if p != p:
        return np.nan
    nums.sort()
    n = len(nums)
    h = (p / 100.0) * (n - 1)
    h_floor = int(h)
    h_frac = h - h_floor
    if h_floor >= n - 1:
        return float(nums[-1])
    if h_floor < 0:
        return float(nums[0])
    return float(nums[h_floor] * (1.0 - h_frac) + nums[h_floor + 1] * h_frac)


def array_percentile_nearest_rank(arr, percentile):
    """``rank = max(1, int((p/100)*n + 0.5))``; return sorted[rank-1]. Empty → nan."""
    nums = _array_finite_nums(arr)
    if not nums:
        return np.nan
    try:
        p = float(percentile)
    except (TypeError, ValueError):
        return np.nan
    if p != p:
        return np.nan
    nums.sort()
    n = len(nums)
    rank = max(1, int((p / 100.0) * n + 0.5))
    rank = min(rank, n)
    return nums[rank - 1]


def array_percentrank(arr, value):
    """``((count of nums <= value) - 1) / (n - 1) * 100``; ``n==1`` → 0.0."""
    nums = _array_finite_nums(arr)
    if not nums:
        return np.nan
    v = safe_float(value)
    if v != v:
        return np.nan
    n = len(nums)
    if n == 1:
        return 0.0
    count = sum(1 for x in nums if x <= v)
    return ((count - 1) / (n - 1)) * 100.0


def map_put_all(dest, src):
    """``dict.update``; no-op if either is not a dict. Return dest."""
    if not isinstance(dest, dict) or not isinstance(src, dict):
        return dest
    dest.update(src)
    return dest


def _matrix_float_array(m):
    """List-of-lists → 2-d float64 ndarray; bad input → None."""
    if isinstance(m, (bool, np.bool_, str, bytes, dict, set, float, int, complex, np.floating, np.integer)):
        return None
    if isinstance(m, np.ndarray) and m.ndim == 0:
        return None
    m = _matrix_ensure(m)
    if not isinstance(m, list):
        return None
    if not m:
        return np.zeros((0, 0), dtype=np.float64)
    ncols = _matrix_ncols(m)
    rows = []
    for row in m:
        if isinstance(row, (list, tuple, np.ndarray)):
            cells = [safe_float(x) for x in row]
        else:
            cells = [safe_float(row)]
        if len(cells) < ncols:
            cells.extend([np.nan] * (ncols - len(cells)))
        elif ncols >= 0:
            cells = cells[:ncols]
        rows.append(cells)
    try:
        return np.asarray(rows, dtype=np.float64)
    except Exception:
        return None


def _matrix_flat_finite(m):
    """Flatten finite numeric cells of a list-of-lists matrix."""
    m = _matrix_ensure(m)
    vals = []
    for row in m:
        cells = row if isinstance(row, (list, tuple, np.ndarray)) else [row]
        for x in cells:
            f = safe_float(x)
            if f == f:
                vals.append(f)
    return vals


def matrix_det(m):
    """``np.linalg.det`` on list-of-lists; non-square / bad input → nan."""
    arr = _matrix_float_array(m)
    if arr is None or arr.ndim != 2 or arr.shape[0] != arr.shape[1]:
        return np.nan
    if arr.shape[0] == 0:
        return 1.0
    try:
        return float(np.linalg.det(arr))
    except Exception:
        return np.nan


def matrix_inv(m):
    """Inverse of a square list-of-lists matrix; bad input → []."""
    arr = _matrix_float_array(m)
    if arr is None or arr.ndim != 2 or arr.shape[0] != arr.shape[1] or arr.shape[0] == 0:
        return []
    try:
        return np.linalg.inv(arr).tolist()
    except Exception:
        return []


def matrix_pinv(m):
    """Moore-Penrose pseudoinverse; bad input → []."""
    arr = _matrix_float_array(m)
    if arr is None or arr.ndim != 2:
        return []
    try:
        return np.linalg.pinv(arr).tolist()
    except Exception:
        return []


def matrix_transpose(m):
    """Transpose list-of-lists; empty / bad input → []."""
    m = _matrix_ensure(m)
    if not m:
        return []
    ncols = _matrix_ncols(m)
    out = []
    for c in range(ncols):
        col = []
        for row in m:
            if isinstance(row, (list, tuple)) and c < len(row):
                col.append(row[c])
            else:
                col.append(np.nan)
        out.append(col)
    return out


def matrix_median(m):
    """Median of all finite cells; empty → nan."""
    vals = _matrix_flat_finite(m)
    if not vals:
        return np.nan
    return float(np.median(vals))


def matrix_mode(m):
    """Mode of flattened finite cells via ``array_mode``."""
    return array_mode(_matrix_flat_finite(m))


def matrix_elements_count(m):
    """``rows * cols`` of a list-of-lists matrix; bad input → 0."""
    m = _matrix_ensure(m)
    return len(m) * _matrix_ncols(m)


def matrix_concat(m1, m2, axis=0):
    """Concatenate along axis 0 (rows) or 1 (cols); mismatch → []."""
    a = _matrix_ensure(m1)
    b = _matrix_ensure(m2)
    try:
        ax = int(axis) if axis is not None else 0
    except (TypeError, ValueError):
        return []

    def _rows(src):
        return [list(r) if isinstance(r, (list, tuple)) else [r] for r in src]

    if ax == 0:
        ca, cb = _matrix_ncols(a), _matrix_ncols(b)
        if a and b and ca != cb:
            return []
        return _rows(a) + _rows(b)
    if a and b and len(a) != len(b):
        return []
    if not a:
        return _rows(b)
    if not b:
        return _rows(a)
    out = []
    for ra, rb in zip(_rows(a), _rows(b), strict=True):
        out.append(ra + rb)
    return out


def matrix_mult(m1, other):
    """Scalar multiply or matmul; bad input → []."""
    a = _matrix_float_array(m1)
    if a is None:
        return []
    if isinstance(other, (bool, np.bool_)):
        other = float(other)
    if isinstance(other, (int, float, np.integer, np.floating)):
        try:
            s = float(other)
        except (TypeError, ValueError):
            return []
        if s != s:
            return []
        return (a * s).tolist()
    b = _matrix_float_array(other)
    if b is not None and b.size > 0:
        try:
            return (a @ b).tolist()
        except Exception:
            return []
    # 1-d vector (list of scalars)
    if isinstance(other, (list, tuple, np.ndarray)):
        try:
            vec = np.asarray([safe_float(x) for x in other], dtype=np.float64)
        except Exception:
            return []
        if vec.ndim != 1 or a.shape[1] != vec.shape[0]:
            return []
        try:
            return (a @ vec).tolist()
        except Exception:
            return []
    return []


def matrix_diff(m1, m2):
    """Element-wise ``m1 - m2``; shape mismatch → []."""
    a = _matrix_float_array(m1)
    b = _matrix_float_array(m2)
    if a is None or b is None or a.shape != b.shape:
        return []
    return (a - b).tolist()


def matrix_get(m, row, col):
    """``matrix.get(id, row, column)``; bad handle/index → nan (no ``len()`` on scalars)."""
    m = _matrix_ensure(m)
    if not m:
        return np.nan
    try:
        r = int(row)
        c = int(col)
    except (TypeError, ValueError):
        return np.nan
    if r < 0 or c < 0 or r >= len(m):
        return np.nan
    row_data = m[r]
    if not isinstance(row_data, (list, tuple, np.ndarray)):
        return np.nan
    try:
        if c >= len(row_data):
            return np.nan
        return row_data[c]
    except (TypeError, IndexError):
        return np.nan


def matrix_rows(m):
    """Row count of a list-of-lists matrix; scalar/bad input → 0."""
    m = _matrix_ensure(m)
    return len(m) if isinstance(m, list) else 0


def matrix_columns(m):
    """Column count of a list-of-lists matrix; scalar/bad input → 0."""
    return _matrix_ncols(_matrix_ensure(m))


def matrix_kron(m1, m2):
    """Kronecker product; bad input (including float64 series) → []."""
    a = _matrix_float_array(m1)
    b = _matrix_float_array(m2)
    if a is None or b is None:
        return []
    try:
        return np.kron(a, b).tolist()
    except Exception:
        return []


def matrix_pow(m, n):
    """Square matrix power; non-square / negative / bad input → []."""
    arr = _matrix_float_array(m)
    if arr is None or arr.ndim != 2 or arr.shape[0] != arr.shape[1]:
        return []
    try:
        exp = int(n)
    except (TypeError, ValueError):
        return []
    if exp < 0:
        return []
    try:
        return np.linalg.matrix_power(arr, exp).tolist()
    except Exception:
        return []


def matrix_is_square(m):
    """True when rows == cols (including 0x0). Bad input → False."""
    m = _matrix_ensure(m)
    if not isinstance(m, list):
        return False
    return len(m) == _matrix_ncols(m)


def _matrix_is_handle(m) -> bool:
    """True when *m* looks like a list-of-lists / ndarray matrix handle."""
    if m is None or isinstance(m, (str, bytes, dict, set, bool, np.bool_)):
        return False
    if isinstance(m, (float, int, complex, np.floating, np.integer)):
        return False
    return isinstance(m, (list, tuple, np.ndarray))


def matrix_is_zero(m):
    """True when every cell is 0. Bad input → False."""
    if not _matrix_is_handle(m):
        return False
    arr = _matrix_float_array(m)
    if arr is None:
        return False
    try:
        return bool(np.all(arr == 0))
    except Exception:
        return False


def matrix_is_identity(m):
    """True when *m* is square identity. Bad / non-square input → False."""
    if not _matrix_is_handle(m):
        return False
    arr = _matrix_float_array(m)
    if arr is None or arr.ndim != 2 or arr.shape[0] != arr.shape[1]:
        return False
    try:
        return bool(np.array_equal(arr, np.eye(arr.shape[0])))
    except Exception:
        return False


def matrix_is_antidiagonal(m):
    """True when off-antidiagonal cells are 0. Bad / non-square → False."""
    if not _matrix_is_handle(m):
        return False
    arr = _matrix_float_array(m)
    if arr is None or arr.ndim != 2 or arr.shape[0] != arr.shape[1]:
        return False
    n = arr.shape[0]
    try:
        off = arr.copy()
        if n:
            idx = np.arange(n)
            off[idx, n - 1 - idx] = 0.0
        return bool(np.all(off == 0))
    except Exception:
        return False


def input_bool(defval=False, *args, **kwargs):
    """Pine ``input.bool`` leak fallback — return *defval* as bool."""
    if defval is None:
        return False
    try:
        return bool(defval)
    except Exception:
        return False


def _series_f64(x):
    """Coerce *x* to 1-d float64; bad input → None."""
    if x is None:
        return None
    try:
        a = np.asarray(x, dtype=np.float64)
        if a.ndim == 0:
            a = a.reshape(1)
        return np.reshape(a, -1)
    except Exception:
        return None


def ta_wad(*args, **kwargs):
    """Pine ``ta.wad`` leak fallback. 0/4/5 args ``(h, l, c, v[, i])``; else nan."""
    try:
        n = len(args)
        if n < 4:
            return np.nan
        high = _series_f64(args[0])
        low = _series_f64(args[1])
        close = _series_f64(args[2])
        vol = _series_f64(args[3])
        if high is None or low is None or close is None or vol is None:
            return np.nan
        if n >= 5:
            i = int(args[4])
        else:
            i = int(close.shape[0]) - 1
        return float(numba_wad(high, low, close, vol, i))
    except Exception:
        return np.nan


def ta_iii(*args, **kwargs):
    """Pine ``ta.iii`` leak fallback. 0/3/4 args ``(h, l, c[, i])``; else nan."""
    try:
        n = len(args)
        if n < 3:
            return np.nan
        high = _series_f64(args[0])
        low = _series_f64(args[1])
        close = _series_f64(args[2])
        if high is None or low is None or close is None:
            return np.nan
        if n >= 4:
            i = int(args[3])
        else:
            i = int(close.shape[0]) - 1
        return float(numba_iii(high, low, close, i))
    except Exception:
        return np.nan


def ta_wvad(*args, **kwargs):
    """Pine ``ta.wvad`` leak fallback. Period-only or ``(h,l,c,v,period[,i])``."""
    try:
        n = len(args)
        if n == 1:
            return np.nan
        if n < 5:
            return np.nan
        high = _series_f64(args[0])
        low = _series_f64(args[1])
        close = _series_f64(args[2])
        vol = _series_f64(args[3])
        if high is None or low is None or close is None or vol is None:
            return np.nan
        period = args[4]
        if n >= 6:
            i = int(args[5])
        else:
            i = int(close.shape[0]) - 1
        return float(numba_wvad(high, low, close, vol, period, i))
    except Exception:
        return np.nan


# ---------------------------------------------------------------------------
# Calendar / timestamp (njit-safe; matches util.time_parts + reference overflow style)
# ---------------------------------------------------------------------------


@numba.njit(cache=True)
def numba_days_from_civil(y, m, d):
    """Days since Unix epoch for civil y-m-d (Howard Hinnant algorithm)."""
    y = y - (1 if m <= 2 else 0)
    era = y // 400 if y >= 0 else (y - 399) // 400
    yoe = y - era * 400
    mp = m - 3 if m > 2 else m + 9
    doy = (153 * mp + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


@numba.njit(cache=True)
def _numba_timestamp_jit(y, m, d, h=0.0, mi=0.0, s=0.0):
    """Unix epoch ms from calendar components with month/day overflow.

    Matches reference Pine ``timestamp(year, month, day, hour, minute, second)``
    enough for TTM windows (``dayofmonth + 27``, ``month=0``, …). Timezone is UTC.
    """
    yi = int(y) if y == y else 1970  # NaN → epoch
    mo = int(m) if m == m else 1
    di = int(d) if d == d else 1
    hi = int(h) if h == h else 0
    mni = int(mi) if mi == mi else 0
    si = int(s) if s == s else 0
    # Normalize month into 1..12 with year carry (month=0 → Dec prior year)
    while mo > 12:
        mo -= 12
        yi += 1
    while mo < 1:
        mo += 12
        yi -= 1
    yi = max(yi, 1)
    yi = min(yi, 9999)
    # day/hour/min/sec may overflow; fold into epoch days + rem seconds
    total_sec = (di - 1) * 86400 + hi * 3600 + mni * 60 + si
    add_days = total_sec // 86400
    rem = total_sec - add_days * 86400
    if rem < 0:
        add_days -= 1
        rem += 86400
    base_days = numba_days_from_civil(yi, mo, 1)
    epoch_days = base_days + add_days
    return float(epoch_days * 86400000 + rem * 1000)


def _is_timezone_string(y):
    """True for Pine timezone names/offsets, False for numeric date-part strings."""
    if not isinstance(y, str):
        return False
    s = y.strip()
    if not s:
        return True
    if any(ch.isalpha() for ch in s):
        return True
    # +0300 / -05:00 offsets (not a signed year like "-3")
    return s[0] in "+-" and (":" in s or len(s) >= 4)


def numba_timestamp(y, m, d, h=0.0, mi=0.0, s=0.0):
    """Unix epoch ms; object-mode None/str/NA coerce; leading timezone skipped.

    Pine ``timestamp(timezone, year, month, day, …)`` arrives as a leading
    string (``"GMT+3"``, ``"America/Chicago"``, ``"+0300"``). Skip it so the
    float64 jit inner never sees ``unicode_type``. Date-part strings
    (``"2021"``) still coerce via ``safe_float``.
    """
    if _is_timezone_string(y):
        y, m, d, h, mi, s = m, d, h, mi, s, 0.0
    fy = _as_njit_float(y)
    fm = _as_njit_float(m)
    fd = _as_njit_float(d)
    fh = _as_njit_float(h)
    fmi = _as_njit_float(mi)
    fs = _as_njit_float(s)
    return _numba_timestamp_jit(fy, fm, fd, fh, fmi, fs)


def _ol_numba_timestamp(y, m, d, h=0.0, mi=0.0, s=0.0):
    def impl(y, m, d, h=0.0, mi=0.0, s=0.0):
        return _numba_timestamp_jit(y, m, d, h, mi, s)

    return impl


numba.extending.overload(numba_timestamp)(_ol_numba_timestamp)


@numba.njit(cache=True)
def numba_utc_parts(ms):
    """Return (year, month, dayofmonth, hour, minute, second, dayofweek).

    dayofweek is Pine-style: 1=Sunday … 7=Saturday.
    """
    # NaN / non-finite → epoch
    if ms != ms:
        t = 0
    else:
        t = int(ms) // 1000
    if t < -62167219200:
        t = -62167219200
    elif t > 253402300799:
        t = 253402300799

    days = t // 86400
    rem = t - days * 86400
    if rem < 0:
        days -= 1
        rem += 86400
    hour = rem // 3600
    rem = rem - hour * 3600
    minute = rem // 60
    second = rem - minute * 60

    # Epoch day 0 (1970-01-01) was Thursday. Python weekday: Mon=0 … Sun=6.
    weekday = (days + 3) % 7  # 0=Mon … 6=Sun
    dayofweek = ((weekday + 1) % 7) + 1  # Pine: 1=Sun … 7=Sat

    z = days + 719468
    era = z // 146097 if z >= 0 else (z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    y = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    day = doy - (153 * mp + 2) // 5 + 1
    month = mp + 3 if mp < 10 else mp - 9
    year = y + (1 if month <= 2 else 0)

    return (
        float(year),
        float(month),
        float(day),
        float(hour),
        float(minute),
        float(second),
        float(dayofweek),
    )


@numba.njit(cache=True)
def numba_dayofyear(ms):
    """UTC day of year (1-366). NaN / inf → NaN, not the epoch day.

    ``numba_utc_parts`` maps NaN to 1970-01-01 and its internal ``doy`` is
    March-based, so this does not return that slot.
    """
    if not np.isfinite(ms):
        return np.nan
    parts = numba_utc_parts(ms)
    year = int(parts[0])
    month = int(parts[1])
    day = int(parts[2])
    before = 0
    if month > 1:
        before += 31
    if month > 2:
        before += 28
    if month > 3:
        before += 31
    if month > 4:
        before += 30
    if month > 5:
        before += 31
    if month > 6:
        before += 30
    if month > 7:
        before += 31
    if month > 8:
        before += 31
    if month > 9:
        before += 30
    if month > 10:
        before += 31
    if month > 11:
        before += 30
    if month > 2 and ((year % 4 == 0 and year % 100 != 0) or (year % 400 == 0)):
        before += 1
    return float(before + day)


@numba.njit(cache=True)
def numba_synthetic_time(n_bars):
    """Default bar-open times when host does not pass a time array (ms).

    ``bar_index * 60_000`` — keeps unit tests / pure compile callers stable.
    Runtime hosts should pass real OHLCV timestamps instead.
    """
    out = np.empty(n_bars, dtype=np.float64)
    for i in range(n_bars):
        out[i] = float(i) * 60000.0
    return out
