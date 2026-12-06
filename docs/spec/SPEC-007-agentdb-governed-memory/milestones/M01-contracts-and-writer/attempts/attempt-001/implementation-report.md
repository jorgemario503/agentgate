# M01 — Contracts, parent-asset writer, dry-run validation

**Milestone:** M01 · **Spec:** SPEC-007 v1.0 (approved) · **Attempt:** 001
**Base commit:** `f050000` · **Implementation commit:** `84731dd`
**Candidate commit (review target):** `ef3270d`
**Note on the review target:** `ef3270d` is `84731dd` plus documentation-only
commits; `9c78963` (this report's final text) is documentation-only on top of it.
Every code path under review is identical in all three.
**Authorized decisions applied:** Q-01, Q-02, Q-03, Q-04 (see §Decisions).

## Summary

Implements the *contracts and the producer*, with no runner changes and no live-store
write. Four modules under `core/memory/`, one test file, 17 tests.

Nothing in `runners/`, `core/injection.py`, `core/agentdb.py` or `agentdb-workspace/` was
touched. No database was written outside `tmp_path` fixtures. No model was called.

## Changed files

| File | Purpose |
|---|---|
| `core/memory/__init__.py` (new, 262 LOC) | Record classes (`EvidenceRef`, `Observation`, `ParentAsset`), key derivation, four builder functions |
| `core/memory/assets.py` (new, 108 LOC) | `put_parent_asset` (writes via `db.assets`), `_retire_previous` upsert guard, `probe_neutral_write` |
| `core/memory/derive.py` (new, 128 LOC) | Deterministic archive → observation derivation; narrow failure classifiers |
| `tests/test_memory_assets.py` (new, 236 LOC) | 17 tests mapped to AC-01…AC-05 and Q-03/Q-04 |

Production LOC added: **498** (all new; nothing removed). Test LOC: 236.

## Requirement coverage

| Req | Satisfied by | Where |
|---|---|---|
| Three record classes (DEC-908) | `EvidenceRef` / `Observation` / `ParentAsset`; E and C stay in the archive | `core/memory/__init__.py` docstring + types |
| Compact parent schema (DEC-906) | `ParentAsset.value()`, `size()` | `core/memory/__init__.py` |
| Evidence required (AC-01) | `EvidenceRef.__post_init__`, `ParentAsset.__post_init__`, re-check in `put_parent_asset` | 3 sites |
| Repository-scoped key (Q-02) | `ParentAsset.key()` → `memory/knowledge/<repo>/<kind>/<slug>` | `core/memory/__init__.py` |
| 1 KB target, no evidence truncation (Q-04) | `_clip` used only on trigger/action; evidence stored whole; `test_asset_stays_within_one_kilobyte`, `test_long_trigger_is_clipped_but_evidence_is_whole` | 2 tests |
| Neutral write path (DEC-902/903) | `put_parent_asset` → `db.assets.put`, retains authorization/audit | `core/memory/assets.py` |
| No conflict on neutral path (Q-03) | `_retire_previous` + `test_upsert_leaves_one_live_record` | 1 test |
| Structured observation (DEC-905) | `Observation` built from tool call + result only | `core/memory/__init__.py` |
| Extensible without a framework (DEC-910) | one builder function per kind; no registry/bus | `build_*` |
| Eval fixtures are fixtures (requirement) | `test_fixtures_do_not_become_assets_automatically` | 1 test |
| No model interaction in capture (frozen req) | `test_derivation_does_no_io_beyond_reading`; module has no client import | 1 test |

## Test commands and results

```
$ PYTHONPATH=$PWD .venv/bin/python -m pytest tests/test_memory_assets.py -q
17 passed in 0.19s

$ PYTHONPATH=$PWD .venv/bin/python -m pytest -q
1597 passed, 5 skipped, 2 warnings in 8.76s
```

Baseline before this milestone, per the previous full run in this session: 1580 passed, 5
skipped. The 17 new tests account for the difference; **no existing test changed status.**

### Q-03 verification (measured, not asserted)

`probe_neutral_write()` on a store built from `budget_optimized`:

```
{'embedding_provider_configured': False, 'embedding_path': False,
 'semantic_conflict_reachable': False, 'assets_api_present': True}
```

And on a scratch store, before/after one `put_parent_asset`:

```
before {'memories': 0, 'conflicts': 0, 'audit_log': 0, 'outcomes': 0}
after 1 {'memories': 1, 'conflicts': 0, 'audit_log': 1, 'outcomes': 0}
```

Kept: authorization, trust derivation, write audit. Absent: embedding path, semantic
conflict, scoring, reinforcement, decay, consolidation.

### Dry-run coverage (AC-05)

Replaying all 36 readable archives (35 files + one extra Telegram history) through
`derive_observations`:

| Measure | Value |
|---|---|
| Tool observations derived | 19 319 |
| Failures derived | **614** |
| Assets built | 614 |
| Distinct keys | **25** |
| Kinds | `failure_recovery` 530 · `tool_lesson` 57 · `environment_fact` 23 · `file_fact` 4 |
| Bytes p50 / max / over 1024 | **459 / 501 / 0** |

`missing_util` correctly resolves the absentee: `timeout` ×10, plus test-only
`x`/`placeholder` names.

## Decisions

| Decision | Applied as |
|---|---|
| **Q-01** stable persisted turn identity | `EvidenceRef.message_index` is the index of the **`tool` message in the persisted session history**. Verified durable: `JsonFileHistoryStore.save` writes the message list whole (`core/history.py:63`) and CLM projects a *view* without rewriting the archive (`core/context/projection.py:1-13`), so the index is stable across restart and compaction. `tool_call_id` persists in the same list — measured: 245/245 tool messages in the largest archive carry it and all 245 match their assistant call id. **The in-memory `_turn_counters` is deliberately not used.** |
| **Q-02** repository dedupe | `ParentAsset.key()` embeds `repository_id`. Re-observing the same condition in the same repo replaces (one live record). Distinct occurrences remain distinct through the evidence list and, when wanted, an explicit `relate()`. Environment facts carry the absent command in `facts["missing_util"]`. **Deviation:** `revision` metadata is not yet captured — the archive does not record repository HEAD per turn. Deferred to M02. |
| **Q-03** `/conflicts` compatibility | No runner behaviour changed; nothing at the `/conflicts` call site (`core/commands.py:90`) was touched. The neutral path produces **no** conflict rows (§Q-03 probe). Documented, and discovered in the process, the residual `temporal` behaviour of `AgentDB.write` — handled by `_retire_previous`. |
| **Q-04** 1 KB | Enforced for trigger/action; evidence untruncated. Measured max 501 B. |

## Findings that change the spec's assumptions

1. **`AgentDB.write` appends; it does not replace.** Two writes to one key produced 2
   live rows *and* 1 `temporal` conflict (measured). AC-02 was unachievable without an
   explicit archive-previous step, which is now `_retire_previous`. The spec's §4.2 claim
   that "`put` is key-addressed so duplicates cannot recur" was **wrong** and is corrected
   here. `assets.find()` also returns duplicates when present.
2. **The advisory `db.assets` API is not conflict-free.** Its docstring ("Nothing here
   scores, ranks…") is true for its own code, but it delegates to `write`, which does run
   `ConflictDetector.check`. On this path the only reachable rule is same-origin →
   `temporal`, so Q-03 holds *in effect*, not *by construction*. This is documented in
   `core/memory/assets.py` and should be surfaced upstream.
3. **Archive-derived classification beats prose, and beats naive grep.** A loose marker
   grep finds 636 candidate failures; 22 of those are false positives (source code, docs,
   pytest quoting "Traceback"). The narrow classifier accepts 614 and rejects all 22 —
   including the 2119 *successful* results that merely mention "error".

## Risks and limitations

- **Derived assets re-state a condition, not a remedy.** `build_*` produce correct
  trigger/action text for a known `failure_kind`, but they do not know *why* it happened.
  They will over-generalise (530 `failure_recovery` rows collapse to few keys). Accepted
  for M01: they are inert until M03 and never reach a prompt before M04.
- **Coverage is 614 observations → 25 keys, i.e. heavy collapsing.** That is the design
  (one asset per condition per repo), but it means the asset set is small and the evidence
  list carries the multiplicity. M04 must measure whether that is useful or merely tidy.
- **`inferred=True` on every archive-derived observation.** Archives predate the M2
  structured execution record, so status is reconstructed. The live hook (M02) will carry
  `execution outcome` directly and set `inferred=False`; the two are not yet reconciled in
  a single metric.
- **No instruction, skill, reflection or inference-outcome builders yet.** The requirement
  is that the design *permits* them without a framework; only the tool/<｜place▁holder▁no▁660｜>environment/
  file builders exist.

## Deviations

| # | Deviation | Justification |
|---|---|---|
| D1 | Added `_retire_previous` (archive-before-write) | AC-02 unachievable otherwise; measured (§Finding 1) |
| D2 | `revision` metadata deferred | not recorded per turn in the archive; M02 |
| D3 | `build_environment_fact` uses `facts["missing_util"]` not `subject` | subject for Bash is the whole command line, not the absent binary |
| D4 | Test file placed in `tests/` beside existing suite | repository convention; no new test tree |

## Open questions for human decision

| ID | Question | Recommendation |
|---|---|---|
| Q-05 | Is 25 distinct keys over 614 observations the intended shape, or should `failure_recovery` be split further (by exit-code class / command family)? | **Keep 25.** Splitting increases key cardinality without evidence it improves retrieval; defer to M04 measurement. |
| Q-06 | Should `_retire_previous` be an agentdb change instead of a host-side loop? | **Host-side for now** (DEC: no agentdatabase release this spec). Propose upstream as `assets.put(replace=True)`. |

## Handoff

Review candidate **`ef3270d`** (implementation `84731dd`; `ef3270d` and `9c78963` are documentation-only increments). This milestone is **not** accepted; it awaits independent
review. No merge, deployment or live-store write was performed.

---

## Corrections after owner review (2026-12-06)

M01's code is unchanged; these correct the *report*. See SPEC-007 Amendment 1.

| M01 claim | Correction |
|---|---|
| "614 failures / 19 319 observations", "9.4%" | **617 / 19 368 = 3.19%**. The earlier figures were a stale run of an early classifier. The 9.4% figure was wrong and must not be cited; it reflected a partially-populated marker set, not the data. |
| "max 501 B" asset size | True only for a one-evidence asset. Real spans: p50 459 B per occurrence; the worst key would be **28 498 B** if every one of its 237 occurrences were kept. Hence the new evidence cap (§A1.4). |
| "AC-05 ≥14/18 exact match" implied satisfied | **Not satisfied.** Measured: 3 reproducible, 10 deferred, 5 out-of-scope. M01 validates failure extraction, not the memory model. |
| "`put` is key-addressed so duplicates cannot recur" | Wrong; `write` appends. Host-side workaround added, now designated **temporary** pending the upstream `replace=` flag (§A3). |
| Q-02 revision metadata deferred | Still deferred; unchanged. |

Reference stability after restart is now **verified** rather than asserted:
`JsonFileHistoryStore` round-trip is byte-identical, and CLM projection does not mutate the
archive (1 096 → 1 096, contiguous `archive_indices`).

---

## Acceptance (recorded 2026-12-06)

**M01 is accepted as a failure-extraction and asset-contract prototype only.**

Accepted: record classes, repository-scoped keys, neutral write path with upsert probe,
archive derivation and narrow classifiers, reference stability across restart and compaction.

Not accepted, and still tracked: the broader memory model (instructions, reflections,
inference outcomes) and the original 18-asset reproduction objective
(**3 reproducible / 10 deferred / 5 out-of-scope**). AC-05 continues to apply to M02–M04.

Decisions resolved after review: Q-05 (three levels), Q-06 (upstream owner assigned, host
workaround frozen), Q-07 (no recurrence threshold), Q-08 (bounded refs + recoverability),
Q-09 (dedicated AgentDB agent). See SPEC-007 Amendment 2.

The review candidate is unchanged: **`ef3270d`**; implementation **`84731dd`**.
