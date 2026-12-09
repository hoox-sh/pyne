---
type: "Document"
title: "Known divergences from reference Pine semantics"
description: "Status: intentional or residual gaps; track until closed or product-scoped."
resource: "docs/known_divergences.md"
tags: [doc, docs, known-divergences]
status: stable
generated:
  by: process:axis-okf/1
  at: 2026-12-09T20:23:27Z
sources:
  - id: tree
    resource: "docs/known_divergences.md"
    title: "docs/known_divergences.md"
    author: process:git
okf_lock: generated
---

# Source

Repo path `docs/known_divergences.md`.

# Outline

- Status at a glance
  - Open divergences
  - Fixed
- Strategy
  - strategy.exit pending brackets (fixed Wave B — trail still OHLC-approx)
  - strategy.order net position (fixed 2026-11-16)
  - strategy.risk. partial on compile path
  - Open/closed trade query surface (compile) — partial honesty
- Technical analysis
  - ta.atr Wilder RMA (fixed Wave B — re-golden dependents)
  - EMA seed (fixed — dual-host SMA seed)
- Evaluator / series
  - var / varip realtime (partial Wave B)
  - timeframe.change (calendar D/W/M, fixed-width otherwise)
  - time() / timeclose() bars-back (fixed 2026-12-09)
  - AugAssign / tuple unpack series bind (fixed Wave B)
  - Omitted bid/ask
- Request / multi-timeframe
  - request.security is not a full HTF re-eval engine
- Linter (tooling, not runtime)
- Product scope notes

# Mentions

- [src/pynescript/compiler](/code/src/pynescript/compiler.md)
- [tests](/code/tests.md)
