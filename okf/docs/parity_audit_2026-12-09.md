---
type: "Document"
title: "Interpret ↔ compile parity audit — 2026-12-09"
description: "Base: local main = origin/main = 960bc206abcc6d9692ddcb2c00b6e72e8e02b532."
resource: "docs/parity_audit_2026-12-09.md"
tags: [doc, docs, parity-audit-2026-12-09]
status: stable
generated:
  by: process:axis-okf/1
  at: 2026-12-09T20:23:45Z
sources:
  - id: tree
    resource: "docs/parity_audit_2026-12-09.md"
    title: "docs/parity_audit_2026-12-09.md"
    author: process:git
okf_lock: generated
---

# Source

Repo path `docs/parity_audit_2026-12-09.md`.

# Outline

- Scope and method
  - Corpus availability (correcting the brief)
- Measured buckets
  - Primary parity fixtures — 9 scripts, 1000 bars, cold cache
  - First-party smoke — 8 scripts, 1000 bars, cold cache
  - Bounded builtin-corpus sample — 20 scripts, 500 bars, cold cache
  - Parity pytest suites
- Gap matrix
  - Known-divergence cross-check (docs/knowndivergences.md)
- Do we have full parity?
- Chosen fix and why
- Proof

# Mentions

- [scripts](/code/scripts.md)
- [tests](/code/tests.md)
