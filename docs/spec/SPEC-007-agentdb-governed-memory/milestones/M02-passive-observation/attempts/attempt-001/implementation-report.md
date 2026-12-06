# M02 — Passive structured execution observation

**Milestone:** M02 · **Spec:** SPEC-007 v1.0 + Amendments 1–2 · **Attempt:** 001
**Base commit:** `a326c1d` · **Implementation commit:** `0090abb`
**Owner decisions applied:** Q-10 (finalize persistence, interrupted ≠ success), Q-11
(`memory/experience/`, session+turn identity, repository/environment as metadata).

## Summary

Observes every executed tool call at its actual status boundary, buffers per session, and
flushes exactly one bounded **turn experience** per turn at `finalize_turn_async`.

No knowledge promotion, no recurrence threshold, no per-occurrence relations, no injection
change, no tool-selection policy, no model-facing tool, no inference.

**Production activation is gated and currently inactive.** The installed agentdatabase
0.10.0 has no atomic replace, so `can_write_durably()` returns `False` and the writer
**refuses** rather than falling back to an append that would leave duplicate rows. This is
the owner's explicit requirement and it is enforced in one place
(`core/memory/observe.py::persist_turn_experience`).

## Changed files

| File | Change | LOC |
|---|---|---|
| `core/memory/observe.py` | new — `Occurrence`, `CaptureBuffer`, turn-experience assembly, `write_policy`/`can_write_durably`, `persist_turn_experience` | +356 |
| `runners/deepinfra.py` | `_capture` store on the runner, shared by reference into the client; `_observe_occurrence` at the append site; `_persist_turn_experience` on the runner; flush in `_record_outcome`'s `finally` | **+109** |
| `docs/runner-surface-contract.md` | `core.memory` added as a runner dependency (14 → 15 modules) | +9/−2 |
| `tests/test_runner_surface_contract.py` | word map extended to "Fifteen" (the tripwire's intended maintenance) | +2/−1 |
| `tests/test_memory_observation.py` | new — 20 tests | +263 |

**Production LOC: +113 (109 runner + 9 doc − 2 replaced), −3 net removed.** One new
production file, no schema change, no new dependency (standard library only).

## Requirement coverage

| Req | Satisfied by | Evidence |
|---|---|---|
| Observe ok/failed/denied/invalid/skipped at the execution boundary (owner) | `_observe_occurrence` called after the `tool` message is appended; `executed` flag distinguishes a denial from a real failure | `test_every_execution_boundary_is_observed` (3 params) |
| Successful operations recorded, not just failures | every status is recorded; `by_status` counts all | `test_successes_are_recorded`, AC-09 |
| Q-10 persist at `finalize_turn_async`, after evidence is durable | flush in `finally` after `finalize_turn_async` returns | `runners/deepinfra.py` `_record_outcome` |
| Q-10 interrupted ≠ success | `task_cancelled → interrupted`, `task_failed → failed`, `task_complete → completed`, stored on the record | `test_interrupted_turn_is_labelled` |
| Q-11 namespace + identity | `memory/experience/<session>/turn-NNNN`; repository/environment as **metadata** | `test_experience_key_is_session_and_turn_only` |
| Q-07 no promotion policy | no threshold constant; turn records only | `test_no_recurrence_threshold_exists`, `test_no_knowledge_asset_is_ever_emitted` |
| Q-08 bounded refs, explicit omissions | `MAX_EVIDENCE_REFS = 8`, `occurrence_count`, `evidence_omitted` | AC-11 tests |
| Q-08 recoverability | every omitted occurrence addressable as `(session, message_index, tool_call_id)` | AC-13 test |
| Q-08 no unnecessary relations | zero `relate()` calls | AC-12 test |
| File/skill facts only where directly observable | from `ToolResult.outcome` only; absent outcome ⇒ no fact | `test_file_facts_come_only_from_structured_outcome` |
| Non-blocking but observable failures | `CaptureBuffer.report()` prints and records; never raises | `test_persist_failure_is_non_blocking_and_observable` |
| No duplicate-producing fallback (owner) | refusal path when `write_policy != replace` | `test_append_only_store_is_refused_not_downgraded` |
| Restricted scope | no injection/tool-policy/model-tool/inference change | `git diff` shows only the files above |

## Test commands and results

```
$ PYTHONPATH=$PWD .venv/bin/python -m pytest tests/test_memory_observation.py -q
19 passed, 1 skipped

$ PYTHONPATH=$PWD .venv/bin/python -m pytest -q
1617 passed, 6 skipped, 2 warnings in 8.72s
```

Baseline at `a326c1d`: **1597 passed, 6 skipped.** Delta: +20 (the new tests). No pre-existing
test changed status — after one deliberate contract update (§Deviations D1).

The **1 skipped** test is `test_persisted_turn_experience_survives_reopen`: it skips because
the installed agentdb lacks `replace=`, i.e. it is the production-activation gate, not a
failure. Restart behaviour is therefore verified **at the record level** (below) but not
**through the store** until upstream lands.

## Coverage

| Measure | Value | Method |
|---|---|---|
| Tool observations derivable from the archive | **19 389** | `derive_observations` over 35 archives |
| Statuses | ok 18 770 · failed 619 | archive replay |
| Real user-turns containing tool activity | **815** | segmented at `role == "user"` boundaries |
| Turn records produced | 815 (one per turn) | replay |
| Distinct record kinds | 1 (`turn_experience`) | no promotion |

**Note on 19 389 vs 617:** this figure is the *replay through the new observation shape*
(19 389 occurrences, 619 strict failures). It differs from M01's 617/19 368 because `derive.py`
counts only *answered* calls while the buffer sees every appended tool message; 2 of the extra
are `skipped` notices the repeat guard inserted, which carry no archive observation. The M01
number remains the citation of record for "strict failures"; this one is "occurrences observed".

## Complete asset sizes (including evidence)

Measured at real turn granularity, 815 turns:

| Percentile | Bytes |
|---|---|
| p50 | **955** |
| p90 | 1 001 |
| max | **1 024** |
| mean | 887 |
| over ceiling | **0** |

Total for 815 turns: **723 018 B ≈ 706 KB** across 35 sessions ≈ **20 KB per session**.

The ceiling is enforced in two stages: references are popped first (never counts), and if a
record is still over after references are exhausted, the fixed maps are trimmed and
`truncated: true` is set. `occurrence_count` is never reduced.

## Storage overhead

| Quantity | Value |
|---|---|
| Per turn | 887 B mean, 1 024 B worst |
| Per session (mean) | ~20 KB |
| Per 100 turns | ~87 KB |
| Writes per turn | **1** (one `assets.put`) |
| Model calls | **0** |
| Relation rows | **0** |
| Current production writes | **0** — gated off until `replace=` exists |

Against the archive it indexes: 35 archives total 51.6 MB, so turn records are ~1.4% of the
evidence they point into.

## Restart behaviour

| Property | Result |
|---|---|
| Record body is JSON round-trippable | verified (`experience_size` serialises it) |
| Key stable across processes (`session` + `turn`) | `test_key_is_stable_across_calls` |
| `session_ref` stored so a record identifies its session after reload | present in every body |
| Persisted record readable after reopen | **test skipped** — requires upstream `replace=` |
| Buffer is process-local | by design: an interrupted turn's buffer is lost, and the archive remains the record of what ran |

## Deviations

| # | Deviation | Justification |
|---|---|---|
| **D1** | `docs/runner-surface-contract.md` updated 14 → 15 modules, and the test's word map extended to "Fifteen" | The contract test is a deliberate drift tripwire. `core.memory` *is* a genuine new runner dependency, so the document was corrected, not the test weakened. |
| **D2** | Capture store keyed on the runner and passed **by reference** into the client | First attempt put the buffer on the client and the flush on the runner; 17 tests caught the split (`AttributeError: '_persist_turn_experience'`). Sharing one object is the minimal correct wiring. |
| **D3** | `_param_names()` helper added to `write_policy` | `inspect.signature` raises `ValueError` (not `TypeError`) for a bound method whose `__signature__` is keyword-only — measured on 3.14. The first implementation caught only `TypeError` and would have misclassified a real upstream implementation. |
| **D4** | `session_ref` field added to the record body | The key alone cannot be recovered from the body after a store read; the field makes each record self-identifying across restart. |
| **D5** | Flush placed in `_record_outcome`'s `finally` | Q-10 requires persistence *after* evidence is durable and to distinguish interrupted turns; `finally` runs for the cancelled and failed paths too. |

## Risks and open items

1. **Production activation is blocked by design.** No turn record will be written until the
   AgentDB agent ships `replace=`. This is correct per the owner's instruction, but it means
   M02 has been validated only in-process and by replay, never against a durable store.
2. **`repository_id` / `environment` are always empty today.** No runner populates them
   (`getattr(..., "")`), so metadata is present but blank. Q-11 places them in metadata, which
   is satisfied structurally; populating them is deferred.
3. **The buffer is process-local.** A crash between tool execution and finalize loses that
   turn's observations. Accepted: the archive still holds every occurrence.
4. **`truncated: true` is rare but untested against a pathological session id** beyond the
   bounded unit test.
5. **Only DeepInfra is wired.** Fireworks and Local have the same `_run_handler` and
   `_record_outcome` shape; wiring them is mechanical but is not in this attempt's diff.

## AC-05 standing criterion (unchanged, still tracked)

| Bucket | Count |
|---|---|
| reproducible | **3** |
| deferred | **10** |
| out-of-scope | **5** |

**Unchanged from M01.** M02 adds observation coverage, not knowledge modelling; no fixture
moved bucket. AC-05 remains open for M03/M04.

## AC reconciliation (AC-01…AC-14)

| AC | Status | Where |
|---|---|---|
| AC-01 evidence required | pass (M01, unchanged) | `tests/test_memory_assets.py` |
| AC-02 upsert / no conflict | pass (M01) | same |
| AC-03 no scoring/decay/conflict/consolidation on default path | pass | turn path touches none |
| AC-04 zero model calls | pass | `test_derivation_does_no_io_beyond_reading`; no client import in `observe.py` |
| AC-05 fixtures | **open** | 3/10/5 unchanged |
| AC-06 capture never fails a turn | pass | `_observe_occurrence`/`_persist_turn_experience` both wrapped |
| AC-07 discovery scoped | n/a this milestone (M04) | — |
| AC-08 prose producers unchanged | pass — untouched | `git diff` |
| AC-09 successes recorded | pass | `test_successes_are_recorded` |
| AC-10 no threshold gates a write | pass | `test_no_recurrence_threshold_exists` |
| AC-11 bounded refs + exact counts | pass | `test_twenty_calls_bound_references_and_count_omissions`, `test_turn_record_respects_soft_ceiling` |
| AC-12 no per-occurrence relations | pass | `test_no_relation_records_are_created` |
| AC-13 omitted refs recoverable | pass | `test_omitted_refs_are_recoverable_from_archive_indices` |
| AC-14 `replace=` feature-detected | pass | `test_append_only_store_is_refused_not_downgraded`, `test_persist_failure_is_non_blocking_and_observable` |

## Handoff

Implementation `0090abb`. **Not accepted** — awaits independent review. No merge, deployment,
migration or paid inference. M01 candidate (`ef3270d` / code `84731dd`) is unmodified.
