---
type: "Document"
title: "Restricted-exec builtins audit: is `__import__` a sandbox escape?"
description: "builtins that includes import outright. Is that a real sandbox."
resource: "docs/security/restricted_exec_builtins_audit_2026-12-10.md"
tags: [doc, docs, restricted-exec-builtins-audit-2026-12-10, security]
status: stable
generated:
  by: process:axis-okf/1
  at: 2026-12-10T12:04:59Z
sources:
  - id: tree
    resource: "docs/security/restricted_exec_builtins_audit_2026-12-10.md"
    title: "docs/security/restricted_exec_builtins_audit_2026-12-10.md"
    author: process:git
okf_lock: generated
---

# Source

Repo path `docs/security/restricted_exec_builtins_audit_2026-12-10.md`.

# Outline

- Verdict
- 1. The allowlist
- 2. Import emit sites
- 3. Data flow: what can reach an import argument?
  - 3.1 Import arguments are compile-time constants
  - 3.2 Library namespace / name / version / alias
  - 3.3 String literals (input.string, request., messages, titles)
  - 3.4 Bare calls and bare names
  - 3.5 Data-flow table
- 4. Adversarial attempts and results
- 5. Threat-model verdict
  - Residual findings (documented, not fixed here)
- 6. Recommended fix
- 7. Regression tests

# Mentions

- [src/pynescript/compiler](/code/src/pynescript/compiler.md)
- [tests](/code/tests.md)
