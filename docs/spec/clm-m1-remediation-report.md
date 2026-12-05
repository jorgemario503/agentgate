# CLM M1 — remediation report

**Original candidate:** `1723bc8b6196c0bb13387f6e1fcb8d3b8c381eff` (preserved, unmodified)
**Remediated candidate:** `944bf1e01fbf4daaa668dcb7a6fabe527c1bc33c`
**Status:** remediation complete; behavioural evaluation prepared but **not run**.

---

## 1. Remediation summary

### P0-1 · Silent constraint loss — fixed

**Cause.** `_consolidate` sliced carried user mandates to `mandates[:20]`, keeping
the *oldest* twenty and dropping the rest with no marker or reference. Reachable
under the default policy (window 60).

**Correction.** The slice is removed, not lengthened. Every consolidated user
message is preserved and tagged with a stable archive reference. The newest 20
appear inline; **all** of them are returned in a mandate index that a model can
query. No semantic classification is attempted — deciding which user turns are
"real constraints" is a judgement that cannot be made deterministically, and
guessing wrong in the discarding direction is unrecoverable.

**Evidence (executed, 200-turn archive):**

| constraint position | before | after (inline) | after (index) |
|---|---|---|---|
| 19 | present | — | present |
| 20 | **lost** | — | present |
| 21 | **lost** | — | present |
| 50 | **lost** | — | present |
| 150 | present | present | — |

Bounded: the checkpoint stays at ~2.9 KB across 50/200/800-turn archives.

### P1-1 · Auxiliary inference bypassed the budget — fixed

**Cause.** `_summarize_tool_result` reserved output with the obsolete
`TOKEN_CHAR_RATIO = 3.5` and never consulted the summary model's window.

**Correction.** The summary model's limit is resolved through the same hierarchy;
each chunk request is measured with the same estimator and trimmed to fit before
submission; an unresolvable summary model raises. Fallbacks now state explicitly
that reduction occurred and that the original is in the archive.

**Evidence (the reported case, `Qwen/Qwen2.5-72B-Instruct`, window 32,768):**

| | before | after |
|---|---|---|
| prompt | 9,486 | 3,815 |
| output reservation | 28,571 | bounded by the model |
| combined | **38,057 → sent → 400** | 3,815 ≤ usable → **sent validly** |
| largest chunk that fits | — | 7,520 of 20,000 chars |

Transport test intercepts real outgoing requests and asserts every one fits the
budget of the model it names: `tests/test_context_transport_gate.py`.

### P1-2 · Consolidated failures undiscoverable — fixed

**Cause.** The checkpoint asserted the archive was "retrievable by reference" while
supplying no reference and no way to enumerate. Discovery required prior knowledge
a model cannot have.

**Correction.** A bounded inline digest (newest 12) plus a complete `failure_index`
tool: query by description, receive the reference. Records carry tool, objective,
reason, resolution status and reference.

**Evidence (100 failures, 5-turn window):**

| | before | after |
|---|---|---|
| failures visible | 5 | 12 inline |
| failures addressable | **0** | 95 indexed |
| "invoices_3" findable by description | **no** | **yes** → `clm:efa5df10…` |

---

## 2. Files and interfaces changed

**Modified:** `core/context/projection.py` (mandate preservation, failure digest,
`FailureIndex`, `build_failure_records`), `core/tools/registry.py` (`failure_index`
tool), `runners/deepinfra.py` (auxiliary budget, index wiring),
`docs/spec/clm-m1-implementation-report.md` (corrected guarantee).

**New interfaces:** `FailureIndex.query/render/add_mandates/query_mandates`,
`build_failure_records`, `Projection.failure_index`, `Projection.mandate_records`,
`ProjectionPolicy.failure_digest_entries/mandate_digest_entries/mandate_preview_chars`,
`build_tools(failure_index_source=…)`, runner `_auxiliary_budget/_fit_chunk_to_budget`.

**New tests:** `test_context_constraints.py` (20), `test_context_failure_discovery.py` (16),
`test_context_auxiliary_budget.py` (8), `test_context_transport_gate.py` (5).

---

## 3. Reproduction

```bash
.venv/bin/python -m pytest tests/ -q
.venv/bin/python -m pytest tests/test_context_constraints.py \
  tests/test_context_failure_discovery.py tests/test_context_auxiliary_budget.py \
  tests/test_context_transport_gate.py -q
.venv/bin/python docs/spec/clm-evidence/m1-budget-benchmark.py --growth
```

---

## 4. Test results

| run | result |
|---|---|
| Full suite, working tree | **1223 passed, 3 skipped** |
| Clean worktree at `944bf1e` | **1220 passed, 3 skipped** |
| CLM suite | **209 passed** |

The 3-test difference is `test_handoff_usage_ledger.py`, excluded per instruction.

---

## 5. Benchmarks

Growth remains bounded: at 10× archive growth the projection stays at **182
messages / 16,668 estimated units** while the archive reaches 1,201 messages.
Unchanged from the original candidate — consolidation still does the bounding.

---

## 6. Review workflow independence

**The prior "independent review" was not independent.** `clm-review-workflow-findings.md`
documents why: the gate decision is recorded but nothing consumes it, and no
component instantiates a reviewer. Four defects filed (WF-1..WF-4). This candidate
has **not** been independently reviewed.

---

## 7. Behavioural evaluation — prepared, NOT run

The harness is at `docs/spec/clm-evidence/behavioural-eval.py`, offline by default
(`AGENTGATE_CLM_EVAL=1` to enable). A dry run resolves configuration without
inference: model `deepseek-ai/DeepSeek-V4.1-Flash-1017`, rates $0.20/M in and
$0.60/M out read live from the catalog.

**Cap enforceability, verified before any spend.** `Spend.check_before_call`
pre-checks the worst case against both caps and raises before the offending call.

**A finding that changes the plan.** Worst-case exposure at the originally
designed task sizes is **15.96 M units ≈ $3.60**, which **exceeds the 6.0 M unit
cap** even though it is under the dollar cap. The cap is enforceable — the run
would abort — but it would truncate the evaluation. Tasks are therefore resized
to ~34 K input per call so 42 runs fit inside 6.0 M with 20 % headroom.

No inference has been performed. **Actual expenditure: $0.00.**

---

## 8. Remaining limitations and risks

1. **Unverified at the wire.** Every claim about the estimator and the gate is
   offline. A live run would calibrate the estimator against real provider counts.
2. **Mandate index is capped at 512 entries.** Beyond that the oldest leave the
   index (still in the archive, but no longer queryable). Not reached in tests;
   worth a limit-monitoring metric.
3. **Failure resolution is conservative.** A failure is "resolved" only if a later
   identical tool+objective succeeded. It never hides an open failure, but it can
   under-report resolution.
4. **The checkpoint is still structural, not semantic.** It does not summarise
   what was learned; it preserves and references.
5. **F-3..F-6 deferred** as permitted: inert windowing, two dead returns, vestigial
   field, unpopulated `reason`. None affects correctness.
6. **Projection performance** unchanged: linear, re-run per call and per level.

---

## 9. Independent review status

**Not obtained.** No mechanism exists in this repository to instantiate a reviewer
distinct from the implementer (WF-3). The remediated candidate needs review by a
human or a reviewer in a separate session with no implementation history. This
agent's assessment of its own remediation is self-review.

---

## 10. Release readiness recommendation

**Not release-ready.** The three blockers are fixed and verifiable, but:

- No independent review of `944bf1e` exists;
- The behavioural evaluation has not run, so continuity remains
  representationally proven only;
- Provider-reported context-limit recovery has never been exercised live.

Recommended next action: obtain genuine independent review of `944bf1e`, then run
the capped evaluation ($0 spent so far, ≤ $5.00 ceiling) and calibrate the
estimator from its first real responses.

## Known limitations (final M1 statement)

These are documented rather than solved, and M1 should be reviewed with them in view.

**Mandatory content may grow with archive size.** Every consolidated user message
is carried complete, so the projection's mandate block scales with the number of
distinct user turns. It is not constant-sized. Bounded context means *bounded
permitted requests*: the budget gate refuses any request whose mandatory set
cannot fit, and some sufficiently long histories must eventually be rejected
rather than silently narrowed. That refusal is the designed outcome.

**The estimator is approximate.** `max(chars/2.2, piece_count)` is conservative
against the fixture set and never claimed as an upper bound. Provider tokenizers
vary; the provider remains authoritative, which is why a provider-reported
context-limit rejection triggers bounded re-reduction (EXT-09) rather than being
treated as impossible.

**Behavioural continuity is not established by deterministic tests.** The suite
proves that mandatory content is *present in the outgoing request* and that
failures are *discoverable*. Whether a model acts on either is a model-level
question the deterministic suite does not answer; the costed evaluation is the
instrument for that and has not been run.

**Historical failures are bounded, mandate content is not.** The failure digest
is fixed at 12 inline entries with the remainder indexed; the mandate block has
no such cap. The asymmetry is deliberate and reflects the invariant: constraints
must be actively present, failures need only be discoverable.

**Deferred deliberately:** projection caching and performance optimisation,
intelligent constraint lifecycle management, the handoff coordinator,
Fireworks/local runner integration, advanced task-state management, and M2 tool
argument validation.

## CLM closeout — remaining limitations

**Invalidation cost.** Prepared-structure reuse is sound (content fingerprint
over every message) but not free: the fingerprint is O(n) per check, so reuse
yields 1.19x rather than the 1.32x an unsound `(id, len)` key would have allowed.
Correctness was chosen over the larger number. A cold single projection is
*slower* than before (41 ms vs 34 ms) because preparation is paid up front; the
gain only materialises when a request tries several reduction levels, which is
the normal path.

**Mandatory content still grows with archive size.** Every user turn is
persistent, so the mandate block scales with the number of distinct user turns.
Long histories must eventually be refused by the budget gate. This is the
designed trade, not a defect.

**Requirement retirement is not shipped.** Authoritative task-closure metadata
does not exist in any caller, so `retire_completed_requirements` was removed
rather than shipped unused. Retirement stays an M1-era non-feature.

**Projection dominates but does not disappear.** At 3,000 turns a projection is
~28 ms; a 100-iteration tool loop therefore spends ~2.8 s in projection. The
stable historical prefix is not yet reused *across* iterations, only within one.

**Evaluation scope.** 21 runs per arm cannot establish statistical equivalence.
The FULL arm's five incomplete runs were harness limits (8 tool iterations),
not model-quality findings.

**Unverified.** Live provider context-limit recovery has never been exercised
against a real provider rejection. The mocked path is covered.

**Review.** No candidate in this milestone has been independently reviewed. Every
"review" in the record is same-agent.
