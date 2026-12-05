# CLM M1 — external review evidence

Branch `review/clm-m1` published. Candidate `063e392917bb5b5abaf3fcf6309cecf055fe53d2`.
Original candidates `1723bc8` and `944bf1e` unchanged and still reachable.

## 1. P0-1 — CONFIRMED OPEN, then corrected

Your rejection was correct. The previous implementation preserved constraints
*archivally* and made them *discoverable*, but not *present*.

**Defect, with evidence.** 80-turn archive, constraint on turn 0, consolidation
window 5:

```
projection.py:595   shown = mandates[-policy.mandate_digest_entries:]   # [-20:]
```

Outgoing request after consolidation contained **neither** "production database"
**nor** "synthetic database". The checkpoint instead said:

> showing the most recent 20 inline. 56 earlier message(s) are indexed and
> retrievable via `failure_index`/archive references — query them rather than
> assuming they did not exist

Answers to the six questions:

1. **No.** Content of constraints older than the newest 20 was not in the request.
2. Only **a count and a pointer to an index**. Not content, not even a reference
   for the omitted ones.
3. **Yes.** Nothing forced discovery before a tool call. A model could execute the
   migration immediately, ignorant of the rule.
4. **It did not.** There was no notion of active / historical / superseded; the
   split was purely positional (newest 20 vs. older).
5. Nothing was rejected: the request was silently narrowed.
6. **None.** The suite asserted presence in `checkpoint + index`, and the helper
   concatenated the index into the haystack — so it passed on retrievability.

**Correction (`063e392`).** `mandates[-20:]` → all mandates. The cap is removed,
not resized, and ordering is no longer positional. If the full set cannot fit,
`smallest_fitting_level` returns `None` and the caller refuses.

## 2. Adversarial regression

`tests/test_context_constraint_preservation.py` — 12 cases, all asserting on the
**outgoing request**, never the index. One test explicitly fails if the
constraint is present only in the index.

| scenario | result |
|---|---|
| early constraint + 50 unrelated instructions | A — present |
| >20 distinct constraints (30) | A — all present |
| multiple constraints in one message | A |
| superseded constraint | A — both visible |
| conflicting constraints | A — both visible |
| beyond consolidation window (120 turns) | A |
| session restart | A |
| mandatory exceeds budget | **B — rejected** |
| constraint absent from request, index-only | test fails by design |

## 3. Constraints inline vs indexed

| | before | after |
|---|---|---|
| inline | newest 20 | **all** |
| index | all | all (retrieval convenience only) |
| omitted from request | beyond 20 | **none** |
| checkpoint size | ~2.9 KB | grows with mandate count |

**Documented trade-off.** Bounded context means *bounded permitted requests*, not
permit-every-history. A history whose mandatory set cannot fit is refused. The
failure digest remains fixed at 12; mandates grow. The earlier claim that both
stay constant was inconsistent and is withdrawn.

## 4. P1-1 verification — source references

| requirement | location |
|---|---|
| summary-model limit resolution | `runners/deepinfra.py:694` `_auxiliary_budget` → `resolve_context_limit(SUMMARY_MODEL_ID)` (catalog only, overrides excluded) |
| complete request estimation | `:795` `budget.measure(self._summary_messages(prefix, fitted))` |
| output reservation | `:783` `per_chunk_tokens = min(SUMMARY_MAX_TOKENS, limit.tokens // 2n)`; `:800` `max_tokens=` |
| chunk construction | `:731` `_fit_chunk_to_budget` — binary search to the largest body that fits |
| final pre-transport validation | `:790-796` fit check, then measure, then emit; refusal at `:791` |
| retry handling | `:799` `try` — no retry on aux; failure returns `""` and the caller states truncation explicitly |
| context-limit recovery | inherited: `ContextBudgetExceeded` re-raised, never retried |
| legacy compaction | `:504` guarded at `:511` by `_context_budget() is not None`; `:1268` always assigns → unreachable in production, pinned by `test_the_production_path_always_assigns_a_budget` |

**Gate validates the model actually submitted:** `budget` is built from
`SUMMARY_MODEL_ID`, the same constant passed as `model=` on the same call.

**Override leakage — found and fixed.** `DEEPINFRA_CONTEXT_WINDOW`/`CONTEXT_WINDOW`
are set for the primary model. They previously applied to the summary model too:
a 1,000,000 override aimed at a 1M primary told the budget a 32,768 summariser
could take 1M units. `_auxiliary_budget` now resolves from catalog metadata only.
Regression: `test_a_large_primary_override_does_not_enlarge_the_summary_model`.
Qwen 32,768 reproduction still passes.

## 5. P1-2 verification — source references

| requirement | location / test |
|---|---|
| `FailureIndex` | `core/context/projection.py` (class, `query`, `render`, `add_mandates`) |
| `failure_index` tool | `core/tools/registry.py` `_make_failure_index`, wired `runners/deepinfra.py` |
| session/workspace isolation | `test_references_are_scoped_by_session_and_workspace` |
| stable references after restart | `test_references_are_stable_across_a_restart` |
| retrieval authorization | reuses `ArtifactStore` (hashed scope dirs, symlink/escape rejection) |
| bounded search results | `query(limit≤50)`; `FailureIndex.MAX_RECORDS=256` |
| missing/expired artifacts | `test_an_unknown_reference_does_not_resolve_to_content` |
| relevance | `test_a_model_can_find_a_failure_without_knowing_its_reference` |
| outside consolidation window | `test_an_old_failure_outside_the_window_is_findable` |
| instructions in historical content | records are data: `test_index_records_are_not_executable_instructions` |
| no replay | `test_projection_never_re_executes_a_completed_call` |

**Confirmed:** failure discovery is retrieval; constraint preservation is
proactive inclusion. They are separate mechanisms and are no longer conflated.

## 6. Approval provenance — honest assessment

**The gate decision was NOT recorded through an authenticated human-controlled
mechanism.** I wrote `HO-1796435691318.gate.json` myself, from the chat
instruction, and set `decided_by: "human-owner (maintainer approval via chat,
2026-12-04)"`. Schema validation passed; **schema validation establishes shape,
not authorization provenance.**

Concretely:

- No authentication was involved. I am the implementing agent and I authored the
  approval record.
- `core/handoff/submit.py` is request-only by design; nothing consumes the gate
  file (FW-1).
- Therefore the record is *evidence that the maintainer stated approval in chat*,
  and *not* evidence that an approval mechanism verified it.

This is the same class of defect as the P0: a record that looks like a control
but is not one. Provisioning backlog item raised separately. No additional
approval records created; no claim of independent review is made.

## 7. Behavioural evaluation — not started

Caps unchanged ($5.00 / 6.0M units). Awaiting resolution of P0 and external
review of `063e392`. **Spent so far: $0.00.**

The 34K/call resizing remains **unvalidated** — I have not yet demonstrated that
the reduced fixtures still push constraints and failures outside the
full-fidelity window. I will not claim they do until measured.

## 8. Provider context-limit recovery — proposal only

**Deterministic first (offline):** mock a provider 400 carrying the context-length
message and assert `ContextBudgetExceeded`-class handling, that the turn does not
retry the identical request, and that no completed tool is re-executed. No
inference, no cost.

**Live probe (smallest safe form), not yet run:** one request, synthetic
messages, no tools, `max_tokens=16`, deliberately sized to exceed a *small* model
window via configuration rather than by bypassing the gate; bounded to 2
attempts. **Cost ≈ $0.01, within the approved $5.** The gate is not bypassed to
manufacture the error — the probe uses a model whose real window is small.

## 9. Remaining release blockers

1. `063e392` has had **no external review**. Three self-review passes found three
   P0/P1 defects; that is an argument for external review, not against it.
2. Behavioural evaluation not run; continuity is representationally proven only.
3. Live context-limit recovery never exercised.
4. The 34K resizing is unvalidated against the "still consolidation-triggering"
   requirement.
