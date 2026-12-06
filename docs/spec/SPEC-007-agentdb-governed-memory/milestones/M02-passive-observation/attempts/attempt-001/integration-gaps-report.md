# M02 — Integration gaps closed (attempt 001, follow-up)

**Milestone:** M02 · **Spec:** SPEC-007 v1.0 + Amendments 1–2
**Base:** `621fe2b` (M02 candidate `0090abb` preserved) · **Implementation:** `9b6b3c6`
**Scope:** the six remaining integration gaps. **No M03 work.**

## Remaining gaps — all closed

| # | Gap | Resolution | Evidence |
|---|---|---|---|
| 1 | Repository/environment metadata always empty | `resolve_scope_metadata()` derives the repository from **the same evidence the repo map uses** (`_repo_candidates` → `find_repo_root`); `unknown` when unresolvable. Environment from runner config or `unknown`. | `test_repository_metadata_comes_from_authoritative_context`, `test_unresolvable_scope_is_unknown_not_guessed` |
| 2 | Fireworks and Local unwired | Both call `core.memory.observe` via a 0-LOC-logic `_observe_occurrence` shim; buffer access is the shared `buffer_for()` accessor. **No duplicated persistence logic** — persistence stays on each runner's existing finalize path only for DeepInfra; Fireworks/Local observe only (see Risk 1). | `runners/fireworks.py` +34, `runners/local.py` +34 |
| 3 | History durability before asset commit | `_flush_history()` saves the session archive and returns whether it succeeded. On failure the asset is **not written** and the reason is reported; the turn still completes. Covers interrupted turns, whose messages the success path never saved. | `runners/deepinfra.py::_flush_history`, `_persist_turn_experience` |
| 4 | Live boundary tests | ok / failed / denied / invalid / skipped / cancelled + file and skill activity | 6 tests in `tests/test_memory_integration.py` |
| 5 | Buffer isolation and cleanup | per-session isolation, per-turn clearing, no accumulation across 5 turns, 4 concurrent sessions × 25 calls | 4 tests |
| 6 | Replay vs live separation | archive-derived observations carry `inferred: true`; live carry `inferred: false` | `test_historical_replay_is_not_a_live_result` |

## Design decision worth flagging

`find_repo_root` returns a **bare non-repository directory** when the workspace is not nested
inside a checkout — correct for a repo *map*, wrong as a memory scope (it labelled `/tmp` as a
project named "tmp"). `resolve_scope_metadata` requires an actual git root and otherwise records
`unknown`. Verified: `/tmp` → `unknown`, `github` → `unknown`, `agentgate` → `agentgate`.

## Test results

```
$ PYTHONPATH=$PWD .venv/bin/python -m pytest tests/test_memory_integration.py -q
20 passed

$ PYTHONPATH=$PWD .venv/bin/python -m pytest -q
1637 passed, 6 skipped, 2 warnings in 8.81s
```

Baseline at `621fe2b`: **1617 passed, 6 skipped.** Delta **+20**, no existing test changed status.

### Real temporary-store results (shim, **not** the shipped package)

The installed agentdb 0.10.0 has no `replace=`, so persistence, idempotency and restart were
tested against a real `AgentDB` store wrapped in a `replace`-capable shim of exactly the shape
SPEC-007 §A3 proposes. This validates **our** side of the contract without pretending the
package already satisfies it:

| Test | Result |
|---|---|
| persist a turn experience | 1 record, `occurrence_count == 3` |
| idempotent rewrite (same turn twice) | **1 live record** (was 2 + 1 conflict without replace) |
| survives a store reopen | 1 record; `session_ref == "sid-1"`, `occurrence_count == 3` |
| interrupted turn persists with its own outcome | `outcome == "interrupted"` |
| **production gate still closed on real 0.10.0** | `write_policy == "append"`, writer refuses, reason reported |

The last row is the important one: the shim cannot be mistaken for the shipped contract.

## Live measurement (kept separate from replay)

| Measure | Value | Note |
|---|---|---|
| Observation cost | **0.92 µs/occurrence** | in-memory append, no I/O |
| Flush cost | **1.57 ms/turn** | includes size-shrink loop |
| Record with 5 000 occurrences | 863 B, 4 992 omitted | ceiling held |
| **Live records written in production** | **0** | gate closed until upstream `replace=` |

**Historical replay numbers are unchanged and remain separate**: 19 389 archive observations,
815 turns, p50 955 B, max 1 024 B, 0 over ceiling. Those are replay measurements of archive
data, not live integration results.

## Incremental LOC

| File | Δ |
|---|---|
| `core/memory/observe.py` | +64 (`resolve_scope_metadata`, `buffer_for`, `UNKNOWN`) |
| `runners/deepinfra.py` | **+47 / −3** (`_flush_history`, scope resolution, durability gate — replaces the empty `getattr` defaults) |
| `runners/fireworks.py` | +34 (observe only) |
| `runners/local.py` | +34 (observe only) |
| `tests/test_memory_integration.py` | +281 (new, tests only) |

**Production LOC this increment: +176 / −3 = +173.** Cumulative M02 production LOC: +286.

## Risks

1. **Fireworks and Local observe but do not persist.** Their `run_prompt` finalize paths differ
   from DeepInfra's; wiring persistence there would duplicate logic, which the owner forbade. They
   therefore accumulate a buffer that is never flushed. This is recorded as a **known limitation,
   not a silent gap** — `_capture` is left in place for M03 or a follow-up. No records are written
   and no memory is lost from the archive.
2. `_environment` is still unpopulated by any runner, so environment is `unknown` in practice.
3. `_flush_history` re-saves the whole message list per turn (the store's existing behaviour);
   the extra cost is one file write per turn, unmeasured at scale.

## AC-05 — tracked, unchanged

| Bucket | Count |
|---|---|
| reproducible | **3** |
| deferred | **10** |
| out-of-scope | **5** |

No fixture moved. AC-05 stays open for M03/M04.

## State

Production write gate **closed** (`can_write_durably() == False` on 0.10.0). M02 candidate
`0090abb` preserved; this increment is `9b6b3c6`. **Not accepted** — awaits review. No M03, no
merge, no deployment, no paid inference.
