# Interpret ↔ compile parity audit — 2026-12-09

**Base:** local `main` = `origin/main` = `960bc206abcc6d9692ddcb2c00b6e72e8e02b532`
**Branch:** `feat/parity-audit-2026-12`
**Question:** do interpret and compile produce the same result on the fixtures we
can run, and where they do not, is the gap a value mismatch, compile coverage,
structural noise, a reference divergence, or by design?

## Scope and method

| Item | Value |
| --- | --- |
| Harness | `scripts/compare_interp_compile.py` (nan-aware `allclose`, `rtol=1e-5`, `atol=1e-6`) |
| Primary fixtures | `tests/fixtures/parity/pine/*.pine` — 9 strategy scripts |
| Secondary fixtures | `tests/fixtures/first_party/*.pine` — 8 always-on smoke scripts |
| Bars | 1000 (primary/secondary), 500 (bounded corpus sample) |
| Compile cache | cold: `PYNE_COMPILE_DISK_CACHE=0` |
| Reports | `.cache/interp_compile_parity.json`, `.cache/parity_first_party.json`, `.cache/parity_builtin_sample.json` |

Commands (from repo root):

```bash
PYNE_COMPILE_DISK_CACHE=0 PYTHONPATH=src .venv/bin/python scripts/compare_interp_compile.py --bars 1000 --limit 50
PYNE_COMPILE_DISK_CACHE=0 PYTHONPATH=src .venv/bin/python scripts/compare_interp_compile.py --dir tests/fixtures/first_party --bars 1000 --limit 50 --out .cache/parity_first_party.json
PYNE_COMPILE_DISK_CACHE=0 PYTHONPATH=src .venv/bin/python scripts/compare_interp_compile.py --dir tests/data/builtin_scripts --bars 500 --limit 20 --out .cache/parity_builtin_sample.json
PYTHONPATH=src .venv/bin/python -m pytest tests/test_interp_compile_parity.py tests/test_compile_expr_parity.py tests/test_expr_parity_r8.py tests/test_parity_r9_kernels.py tests/test_compile_na_parity.py tests/test_parity.py -q --tb=short
```

### Corpus availability (correcting the brief)

The brief said `tests/data/builtin_scripts/` and `tests/data/set0*/` were absent
(gitignored). On this host they are **present but untracked**:

| Directory | Files |
| --- | --- |
| `tests/data/builtin_scripts` | 150 |
| `tests/data/set01` … `set04` | 253 / 254 / 988 / 985 |
| `tests/data/set05` | 7,855 |
| `tests/data/set06` | 14,540 |

They remain gitignored, so CI still does not run them. To stay inside the audit
timebox I ran a **bounded 20-script sample** of `builtin_scripts` (not the whole
corpus); the result is reported below and is not a full-corpus claim.

## Measured buckets

### Primary parity fixtures — 9 scripts, 1000 bars, cold cache

| Bucket | Count |
| --- | --- |
| OK | **9** |
| fill_background_only | 0 |
| both_error_same | 0 |
| expected_error | 0 |
| both_error | 0 |
| MISMATCH | 0 |
| interp_error | 0 |
| compile_error | 0 |
| TIMEOUT / FAIL | 0 |
| structural_only | 0 |

Exit 0. No value/nan mismatch, no compile-only failure.

### First-party smoke — 8 scripts, 1000 bars, cold cache

All buckets 0 except **OK = 8**. Exit 0.

### Bounded builtin-corpus sample — 20 scripts, 500 bars, cold cache

| Bucket | Count |
| --- | --- |
| OK | **17** |
| expected_error | 1 |
| both_error | 1 |
| compile_error | 1 |
| MISMATCH | 0 |
| interp_error | 0 |
| fill_background_only / structural_only | 0 |

Exit 0 (the harness treats matched errors as non-fatal by default). The three
non-OK rows are classified in the gap matrix.

### Parity pytest suites

| Run | Result |
| --- | --- |
| Before the fix | `144 passed, 1 skipped in 301.06s` (exit 0) |
| After the fix | `144 passed, 1 skipped in 33.00s` (exit 0) |

## Gap matrix

| Category | Script / feature | Interpret vs compile evidence | Severity | Status | Fixable |
| --- | --- | --- | --- | --- | --- |
| Value mismatch | none observed | 9/9 + 8/8 OK; `MISMATCH=0` | — | none in measured set | n/a |
| Compile coverage | `builtin_scripts/awesome_oscillator.pine` | interpret OK; compile `NameError: name 'locals' is not defined` (alert codegen, `compiler.py:1653`) | High (compile-only) | open — known pre-existing red | separate card (alert codegen) |
| Compile coverage / reference divergence | `builtin_scripts/auto_fib_retracement.pine` | interpret raises the expected “not enough data” error; compile raises `TypeError: update() missing 27 required positional arguments` (UDT/library lowering) | Medium (both fail, different messages) | open | separate card (UDT/library codegen) |
| Expected error (by design) | `builtin_scripts/auto_fib_extension.pine` | both raise the same “Not enough data to calculate Auto Fib Extension…” after normalisation | Low | expected | n/a |
| Structural-only | none | 0 key-only residuals | — | — | n/a |
| Reference divergence — fixed | `time()` / `time_close()` `timeframe_bars_back` | was accepted-and-ignored (returned the unshifted bucket); now shifts by N bars of the selected timeframe on both hosts | High (silent wrong timestamp) | **fixed 2026-12-09** | done |
| By design (not attempted) | D-01 trail stops | interpret feed ticks ratchet per tick; compile bar-level; intra-print order pinned | — | open, by design | out of scope per brief |
| By design (not attempted) | D-02 `max_position_size` | %-of-equity default, contracts via env; cash without FX | — | open, by design | out of scope per brief |
| By design (not attempted) | D-03 MAE/MFE | interpret tick path tick-accurate; compile bar-granular | — | open, by design | out of scope per brief |
| By design (not attempted) | D-04 realtime `varip` | numeric nopython does not poll; object mode owns ticks | — | open, by design | out of scope per brief |
| By design (not attempted) | D-06 `request.security` | no full HTF re-eval; allowlisted resample only | — | open, by design | out of scope per brief |

### Known-divergence cross-check (`docs/known_divergences.md`)

- **D-01** still open: “Trail stops (`trail_*`) … compile fill timing stays bar-level” (Open divergences table; § Strategy → exits). Intra-print order is pinned by `tests/test_intratick_order.py`.
- **D-02** still open: “`max_position_size` %-of-equity by default, absolute contracts via `PYNE_STRATEGY_RISK_CONTRACTS=1`” (§ Strategy → risk).
- **D-03** still open for compile granularity: “compile bar-level remains bar-granular” while the interpret feed tick path is tick-accurate (§ Strategy → trade queries).
- **D-04** still open/by design: “Numeric nopython does not poll … Unconfirmed ticks roll back …” (§ Evaluator → var/varip).
- **D-06** still open: “No full HTF expression re-eval engine; `gaps` / `lookahead` still unused on passthrough …” (§ Request → security).

None of the five is stale in the tree; all remain deliberate residuals, not
unmeasured regressions.

## Do we have full parity?

**No full-parity claim is made.** Measured result:

- On the **specified fixture set** (9 parity + 8 first-party), interpret and
  compile are **17/17 clean** — zero value mismatches, zero compile-only
  failures.
- On a **bounded 20-script sample** of the locally-present builtin corpus,
  **17/20 clean**, with one matched expected error, one both-fail-with-different
  messages, and one compile-only failure (`NameError: locals` in alert codegen).
- Remaining categories: **compile coverage** (alert codegen; UDT/library
  lowering) and **reference divergences by design** (D-01, D-02, D-03, D-04,
  D-06). No numeric value mismatch was observed in the measured set.

The two compile-coverage rows are pre-existing and are not caused by this
change. The brief explicitly lists the alert `NameError: locals` as a known
pre-existing red, so it was classified, not fixed here.

## Chosen fix and why

The specified fixtures were green, so the actionable gap is the documented
missing October-2025 surface: **`timeframe_bars_back` on `time()` /
`time_close()`**. Before the fix the parameter was accepted and silently
ignored, so a script asking for a past/forward HTF timestamp received the
current bucket — a wrong value with no error. That is higher severity than the
pre-existing compile-coverage rows (which fail loudly) and is fully in scope.

Implemented on both hosts through one shared resolver:

- `_eval_time_call` (`ast/evaluator/builtins/timeframe.py`) applies
  `timeframe_bars_back`: positive = past bar on the selected timeframe,
  negative = expected forward; `time_close` returns the shifted bucket end.
- Interpret (`ast/evaluator/builtins/utility.py`) resolves chart `bars_back`
  first from the `time` / `time_close` history (clamped), then calls the shared
  resolver.
- Compile (`compiler/compiler.py`, `compiler/numba_builtins.py`) emits
  `pine_time_shift` for chart `bars_back` and forwards `timeframe_bars_back`.
- Disk IR cache bumped to v68 because generated IR semantics changed.

**Residual, stated honestly:** the HTF shift uses the existing fixed-width UTC
bucket grid (calendar D/W/M are not exchange-calendar-shifted), and chart
`bars_back` on irregular/gapped feeds approximates the bar sequence by
`N × chart width`. Negative chart `bars_back` clamps to the current bar because
the chart series has no future samples. These are documented in
`docs/known_divergences.md` § `time()` / `time_close()` bars-back.

## Proof

| Check | Command | Result |
| --- | --- | --- |
| Primary parity | harness, 9 scripts | 9 OK, exit 0 |
| First-party parity | harness, 8 scripts | 8 OK, exit 0 |
| Bounded corpus sample | harness, 20 scripts | 17 OK / 1 expected / 1 both_error / 1 compile_error |
| New dual-host tests | `pytest tests/test_timeframe_bars_back.py tests/test_time_timeframe_bucket.py` | 21 passed, exit 0 |
| Surrounding time suites | `pytest tests/test_utility_time.py tests/test_time_parts.py tests/test_chart_timeframe.py tests/test_timeframe_utility_coverage.py tests/test_runtime_package.py` | 95 passed, exit 0 |
| Parity suites after fix | 6-file parity suite | 144 passed, 1 skipped, exit 0 |
