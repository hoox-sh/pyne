# pyne

pyne is the Python toolchain for Pine Script: parser, linter, interpreter, compiler, language server, and Pro API, shared by the CLI, AXIS, and the edge workers. This glossary fixes one word per concept so code, docs, and agents describe the same pipeline.

## Language

### Representation

**Pine Script**:
The charting language that pyne parses and executes; the language, not an individual program.
_Avoid_: Pine, PineScript, pinescript

**Script**:
A single Pine program; the unit a run executes.
_Avoid_: program, source, file

**AST**:
The generated tree that represents a parsed script's structure; the shared input to lint, interpret, and compile.
_Avoid_: parse tree, syntax tree, CST

**Parse**:
The pipeline stage that turns Pine source text into an AST.
_Avoid_: build, compile, lex

**Unparse**:
The pipeline stage that regenerates Pine source from an AST; a semantic round-trip, not byte-identical.
_Avoid_: format, print, dump

**Bar**:
One OHLCV time step; the unit of the bar loop.
_Avoid_: candle, row, tick

**Series**:
A time-indexed value stream with history access (`close[1]`); the runtime's core data type.
_Avoid_: array, buffer, column

**Builtin**:
A host-provided Pine function or value addressed by a dotted namespace (`ta.rsi`, `strategy.entry`), as opposed to user code.
_Avoid_: native, API, function

**Lint**:
Static analysis of a script that reports diagnostics without executing it.
_Avoid_: check, validate, analyse

### Execution

**Interpret**:
The execution mode that walks the AST bar by bar; the semantic oracle that compile must match.
_Avoid_: evaluator, interpreter, evaluation

**Compile**:
The execution mode that lowers a script to Python/Numba source or an object-mode bar loop; it must match interpret where eligible.
_Avoid_: compiler, JIT, transpile

**Runtime**:
The multi-bar host that executes a script over OHLCV in interpret, compile, or auto mode and returns a result envelope.
_Avoid_: engine, evaluator, backend

**Run**:
One pass of a script over an OHLCV series.
_Avoid_: execution, job, backtest

**Bars-back shift**:
A timestamp offset on `time()` / `time_close()`: chart `bars_back` moves N chart bars first, then `timeframe_bars_back` moves N bars of the selected timeframe (positive = past, negative = expected forward).
_Avoid_: time offset, lookback

**Delta**:
The tail-only frame on the live WebSocket that carries only the cells changed since the previous frame; the client splices it onto its cached result.
_Avoid_: diff, patch, update, incremental

**Live session**:
A stateful binding of a Runtime to a stored series in the Pro API live plane, advanced by appends and last-bar ticks.
_Avoid_: session, feed session, engine session, LSP session

### Runtime outputs

**Plot**:
A named series registered for chart display during a run.
_Avoid_: series, chart, line

**Drawing**:
A line, box, label, or table object created by a script and collected for the chart.
_Avoid_: shape, graphic, annotation

**Strategy event**:
A structured record of a strategy order, fill, or exit emitted during a run.
_Avoid_: trade, order, signal

**Aggressor side**:
The current 1T aggressor classification: 1 when the buyer removes liquidity, 2 when the seller does, and na when unknown, absent, or off the 1T timeframe.
_Avoid_: aggressor flag, aggressor direction

**Host column**:
A named per-bar float64 series supplied by the host to the compiler (`aggressor_side`, `bid`, `ask`), read as `<name>[__bar_idx]` and na when the host omits it; interpret exposes the same names so both backends agree.
_Avoid_: extra array, side channel, tick column

### Surfaces

**LSP**:
The language-server process (`pyne-lsp`) that serves diagnostics, completion, hover, navigation, and formatting to editors over the Language Server Protocol.
_Avoid_: langserver, language server daemon

**Pro API**:
The HTTP service for running scripts, previews, backtests, auth, and live data.
_Avoid_: backend, server, Flask app, API

**Datafeed**:
The realtime market-data gateway process that streams candles and trades to the Pro API and AXIS; a data provider is its historical-fetch counterpart, not a synonym.
_Avoid_: data feed, feed, data provider

**AXIS**:
The charting PWA that consumes pyne results for display; a separate product, not part of this repo.
_Avoid_: frontend, chart UI, the app

**CLI**:
The `pyne` command group (alias `pynescript`) for working with scripts from a shell.
_Avoid_: command line, pyne-cli

### Access

**Raw key**:
The bearer secret returned once when an API key is minted; it is never stored.
_Avoid_: API key, token, secret

**key_id**:
The stable 12-hex public identifier for an API key record, safe to display.
_Avoid_: key ID, id, fingerprint

**key_hash**:
The stored digest used to verify a raw key without keeping the secret.
_Avoid_: hash, password, digest

**Key store**:
The persistence layer that holds API key records.
_Avoid_: key backend, store backend, key database

**ADMIN_TOKEN**:
The environment secret that gates admin key minting; when unset, minting is disabled.
_Avoid_: admin key, master key, API token

## Working vocabulary

**card**:
A single row on the `.oo/board.md` board, owned by one seat and carrying one status.
_Avoid_: task, ticket, issue

**seat**:
A named role in the agency with one domain and one owner (e.g. `oo-spec-1`); the unit of ownership.
_Avoid_: agent, bot, role

**proof**:
The command attached to a card that a checker can re-run to accept the claim.
_Avoid_: evidence, checklist, log, test output, pasted output

**handoff**:
The seven-field record (from, to, objective, artifacts, decisions, open questions, next gate) that moves work between seats.
_Avoid_: status update, message, transcript

**rung**:
The autonomy level of a seat that sets what it may do without asking.
_Avoid_: level, permission, role

**gate**:
The six ask-first conditions (money, permissions, migrations, production, deletion, external messages) that stop irreversible work.
_Avoid_: checkpoint, approval, rule

**Ready for Review**:
The board status meaning the owner is finished and proof is attached, but no checker has accepted it.
_Avoid_: review, pending, almost done

**Done**:
The board status meaning a checker seat accepted a command proof that this process ran.
_Avoid_: complete, finished, shipped

## Design language (adopted)

Adopted house language for design discussions. Do not substitute component, service, API, or boundary.

**Module**:
Anything with an interface and an implementation, at any scale from function to package.
_Avoid_: unit, component, service

**Interface**:
Everything a caller must know to use a module correctly, including invariants, ordering, errors, and performance.
_Avoid_: API, signature

**Implementation**:
The body of code inside a module, as distinct from the adapter at its seam.
_Avoid_: internals, code

**Depth**:
Leverage at the interface: how much behaviour a caller can exercise per unit of interface learned.
_Avoid_: complexity, size

**Seam**:
The location where a module's interface lives and behaviour can be changed without editing in place.
_Avoid_: boundary

**Adapter**:
A concrete thing that satisfies an interface at a seam; a role, not a substance.
_Avoid_: wrapper, driver

**Leverage**:
What callers get from depth: more capability per unit of interface.
_Avoid_: reuse

**Locality**:
What maintainers get from depth: change, bugs, and verification concentrate in one place.
_Avoid_: cohesion

<!-- oo:glossary:begin -->
## Engineering vocabulary

Shared ground for humans and seats, adapted from the codebase-design skill.
Use these terms exactly; do not substitute near-synonyms.

- **Module** — anything with an interface and an implementation. Scale-agnostic: a function, a package, or a tier-spanning slice. _Avoid:_ unit, component, service.
- **Interface** — everything a caller must know: the signature plus invariants, ordering constraints, error modes, required configuration. _Avoid:_ API, signature (both too narrow).
- **Implementation** — what sits behind the interface. _Avoid:_ guts, internals.
- **Depth** — leverage at the interface: how much behaviour a caller exercises per unit of interface learned. A deep module hides a lot behind a small interface.
- **Seam** — where you can alter behaviour without editing in that place; the location where an interface lives. _Avoid:_ boundary (overloaded with bounded context).
- **Adapter** — a concrete thing that satisfies an interface at a seam. _Avoid:_ wrapper, shim.
- **Leverage** — what callers get from depth.
- **Locality** — what maintainers get from depth: change, bugs, and verification concentrate in one place.
- **Deep module** — small interface, large implementation. The default goal.
- **Shallow module** — the interface is nearly as complex as the implementation; complexity leaks to every caller. _Avoid:_ pass-through helpers.

## Maintaining this file

1. Coin the term in code and here in the same change.
2. One line per term; link the doc that owns the detail instead of growing entries.
3. If this file and the code disagree, one of them is wrong — fix it in the same change.
4. Reviewers: flag domain terms that appear without an entry here.
<!-- oo:glossary:end -->
