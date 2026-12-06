# SPEC-007 · Status

**Spec version:** 1.0 · **Approved decisions:** Q-01…Q-04 (recorded) · **Base:** `f050000`

## Milestones

| ID | State | Candidate |
|---|---|---|
| M01 contracts + writer + dry-run | **implemented, awaiting independent review** | `3d33660` (code as of `84731dd`) |
| M02 passive hook | not started — blocked on M01 gate | — |
| M03 subtraction | not started | — |
| M04 discovery + overhead | not started | — |

## M01 state

- Implementation: `core/memory/{__init__,assets,derive}.py`, `tests/test_memory_assets.py`.
- Checks: `17 passed` (new); full suite `1597 passed, 5 skipped`; baseline was 1580 passed,
  5 skipped — no existing test changed status.
- Report: `milestones/M01-contracts-and-writer/attempts/attempt-001/implementation-report.md`.
- **Not accepted.** No `gate-decision.json` exists; a reviewer must inspect the candidate first.

## Two spec corrections found during M01

1. `AgentDB.write` **appends**; it does not replace. Two writes to one key yield 2 live rows
   and 1 `temporal` conflict (measured). `put_parent_asset` now archives the previous row
   first, so one live record remains and the neutral path creates no conflict.
2. `db.assets` is not conflict-free *by construction* — it delegates to `write`, which runs
   `ConflictDetector.check`. Q-03 holds in effect because only the same-origin `temporal`
   rule is reachable here, not because the check is absent.

## Open questions

| ID | Question | Recommendation |
|---|---|---|
| Q-05 | 25 distinct keys over 614 observations — intended shape, or split `failure_recovery` further? | keep 25; measure at M04 |
| Q-06 | Should the archive-previous upsert be an agentdb change? | host-side now; propose `assets.put(replace=True)` upstream |

## Not done, deliberately

No runner edit, no `core/injection.py` change, no live-store write, no model call, no merge,
no deployment, no migration.
