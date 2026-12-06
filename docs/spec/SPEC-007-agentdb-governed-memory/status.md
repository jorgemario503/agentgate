# SPEC-007 · Status

**Spec version:** 1.0 · **Approved decisions:** Q-01…Q-04 (recorded) · **Base:** `f050000`

## Milestones

| ID | State | Candidate |
|---|---|---|
| M01 contracts + writer + dry-run | **ACCEPTED as failure-extraction / asset-contract prototype** | `ef3270d` (code `84731dd`, unchanged) |
| M02 passive structured observation | **implemented, consolidated; awaiting upstream `replace=` for end-to-end validation** (write gate closed) | `0090abb` → `9b6b3c6` → `3b021f2` |
| M03 subtraction | not started | — |
| M04 discovery + overhead | not started | — |

## M01 state

- Implementation: `core/memory/{__init__,assets,derive}.py`, `tests/test_memory_assets.py`.
- Checks: `17 passed` (new); full suite `1597 passed, 5 skipped`; baseline was 1580 passed,
  5 skipped — no existing test changed status.
- Report: `milestones/M01-contracts-and-writer/attempts/attempt-001/implementation-report.md`.
- **Not accepted.** No `gate-decision.json` exists; a reviewer must inspect the candidate first.

## Decisions resolved after M01 review

| ID | Resolution |
|---|---|
| Q-05 | Three levels (occurrence / experience / knowledge); no target key count |
| Q-06 | Atomic replace is AgentDB's; dedicated upstream agent assigned |
| Q-07 | No automatic recurrence threshold; recurrence is metadata |
| Q-08 | ≤8 evidence refs + explicit omitted count; recoverable from the archive |
| Q-09 | Host-side `_retire_previous` frozen, not expanded |

## Corrections applied to the M01 report

- Failure rate is **617 / 19 368 = 3.19%** (the earlier 614/19 319 and "9.4%" were wrong).
- Parent record size including evidence: p50 459 B; worst key **28 498 B** if unbounded.
- 18-asset criterion: **not satisfied** — 3 reproducible / 10 deferred / 5 out-of-scope.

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

## M02 state

- Code: `core/memory/observe.py`; `runners/deepinfra.py` (+109); contract doc 14 → 15 modules.
- Checks: `19 passed, 1 skipped` new; full suite **1617 passed, 6 skipped** (baseline 1597/6).
- Sizes: 815 real turns → p50 955 B, max 1 024 B, **0 over ceiling**; ~20 KB/session.
- **Production writes: 0.** `can_write_durably()` is False on agentdb 0.10.0, so the writer
  refuses rather than appending duplicates (owner requirement). Activation awaits the
  upstream `replace=` contract.
- AC-05 unchanged: 3 reproducible / 10 deferred / 5 out-of-scope.
- Report: `milestones/M02-passive-observation/attempts/attempt-001/implementation-report.md`.

## M02 integration increment (`9b6b3c6`)

- Scope metadata from authoritative context (`unknown` when unresolvable); Fireworks/Local wired
  to observe (not persist); history flushed before asset commit, including interrupted turns.
- Tests: **1637 passed, 6 skipped** (was 1617/6; +20).
- Real temp-store persistence/idempotency/restart verified behind a `replace`-capable shim;
  the shipped 0.10.0 gate is separately asserted to remain **closed**.
- Live cost: 0.92 µs/occurrence, 1.57 ms/turn. **Live records written: 0** (gate).
- AC-05 unchanged: 3 / 10 / 5.
- Report: `milestones/M02-passive-observation/attempts/attempt-001/integration-gaps-report.md`.

## M02 consolidation (`3b021f2`)

- One finalization path for all three open-model runners; **0 duplicated helpers** (was 3+3).
- Buffers cleared in a `finally` on every terminal path, including a closed write gate.
- Environment resolves to `AGENTGATE_ENV` / `local`; Claude documented as uncovered.
- Tests: **1645 passed, 6 skipped** (+8). Cumulative M02 production LOC **+822 / −26**.
- Gate: `write_policy == "append"`, `can_write_durably() == False`. **0 production writes.**
- AC-05: 3 / 10 / 5, unchanged.

**Holding for the upstream atomic-replacement candidate** to run end-to-end persistence,
idempotency, authorization, restart and overhead against the real implementation.
