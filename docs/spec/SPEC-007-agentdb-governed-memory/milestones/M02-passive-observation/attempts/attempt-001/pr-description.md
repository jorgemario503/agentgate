# M02 — Passive structured execution observation

**Spec:** SPEC-007 v1.0 + Amendments 1–2 · **Milestone:** M02 · **Attempt:** 001
**Depends on:** agentdatabase **0.11.0** (upstream `bbeca8a`, tag `v0.11.0`)
**Base:** `3b021f2` · **Candidate:** see final SHA in the handoff

## What this delivers

Passive memory production from **actual execution outcomes**, replacing prose heuristics.

| Level | Record | Bounded by |
|---|---|---|
| Occurrence | in-memory per session, then the archive | session length |
| Turn experience | one `db.assets.put` per `(session_id, turn_num)` under `memory/experience/` | 1 per turn, ≤1 KB |
| Knowledge | **nothing automatic** (Q-07 forbids promotion) | — |

Observed at the execution boundary for **every** status: `ok`, `failed`, `denied`, `invalid`,
`skipped`, `interrupted`. No model call, no inference, no injection change.

## Dependencies

- `agentdatabase>=0.11.0` — `db.assets.put(..., replace=True)` and `AgentDB.write(replace=True)`.
- The writer **refuses** (never appends) when the installed package lacks the contract, so the
  store can never accumulate duplicate live records for one turn.

## Verified

| Area | Evidence |
|---|---|
| End-to-end persistence | 10 tests against the real contract |
| Authorization | deny-by-default writes nothing, reports a problem |
| Concurrency | 6-thread barrier → 1 live, 6 retained, 0 errors |
| Rollback | failed insert restores the prior live record |
| Session close | unfinalized turn persists as `interrupted`, buffer cleared |
| Restart | record readable after reopen |
| Gate | unsupported refuses / supported permits / environment-aware |
| Overhead | p50 1.21 ms per turn; ~584 B logical, ~1 085 B file per archived version |

## Tests

`1660 passed, 5 skipped`.

## Subtraction (S1–S4)

`derive.py` → `tools/archive_derivation.py`; four prototype builders → `tools/asset_prototypes.py`;
`_retire_previous` removed (upstream owns replacement); diagnostic probe → tests.
**S5 deferred, S6 (skill observation) retained.**

## Not in this PR

Claude runner coverage (deferred), retention policy (consumer-defined by design), M03.

## Review notes

1. `_retire_previous` is **gone** — verify nothing still compensates host-side.
2. Session-close flush ordering matters: the client must still be registered when the history is
   saved, or the durability guard correctly refuses the write. Covered by a test.
3. `probe_neutral_write` moved to tests; the runtime gate is unchanged and still tested.
