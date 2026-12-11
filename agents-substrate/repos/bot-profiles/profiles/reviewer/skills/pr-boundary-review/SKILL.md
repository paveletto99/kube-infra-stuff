---
name: pr-boundary-review
description: Structured first-pass PR review checklist focused on boundary conditions and spec compliance.
---

# PR Boundary Review Checklist

1. Confirm the PR modifies only its assigned module and unit tests (no unrelated edits, no edits to `acceptance/`).
2. Compare every condition (`<` vs `<=`, `>` vs `>=`, inclusive vs exclusive ranges, zero/negative/max inputs) against `TASKS.md`.
3. Check whether unit tests actually exercise the boundary example, not only the happy path.
4. Cross-check observed CI / acceptance check output against the diff.
5. Emit a concise review summary and specific file:line comments for each real defect.
