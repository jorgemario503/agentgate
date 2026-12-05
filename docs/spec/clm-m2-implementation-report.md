# CLM M2 — Execution integrity: implementation report

**Milestone:** CLM Phase 1, M2 (execution integrity)
**Review candidate:** pending — see §10 (re-review follow-up)
**Previously reviewed:** `e4f1843` (PR #61 head as first submitted)
**Base:** `origin/main` @ `3387104` (merge base `3387104`)
**Governing inputs:**
- `docs/spec/clm-m2-tool-lifecycle-assessment.md` (defines F1–F4; brought in at `57bf981`)
- `docs/spec/context-lifecycle-spec.md` §7, §10, §11 (tool-call validation, regression testing)
- `docs/spec/clm-m1-implementation-report.md` §12 (M2 backlog)
- `docs/spec/clm-decision-resolution.md` §5.2, Q-6, Q-9 (M2 scope boundaries)

**Scope discipline:** this milestone implements **F1–F4 only**. Passive AgentDB
observation hooks, durable outcome storage, model-written consolidation
checkpoints, and archive rotation are explicitly **out of scope** and are not
present in this diff.

---

## 1. Summary

Four confirmed harness defects are closed. Each is independently testable and
none introduces a new abstraction or a model-facing change.

| Finding | Defect | Status |
|---|---|---|
| **F1** | `Write` with no `content` wrote a zero-byte file and reported success | **Fixed** — and implemented more generally than specified |
| **F2** | Every parse failure collapsed to `{}`, so the handler ran anyway | **Fixed** |
| **F3** | A model could repeat one broken call indefinitely (the incident: 15) | **Fixed** — plus two regressions found in review |
| **F4** | Execution status was only inferable by parsing prose | **Fixed** |

Two further defects were found and fixed **during this milestone**, neither in
the original assessment. Both are in `d0f95ea`'s F3 as first landed, and both
would have shipped a guard that was worse than no guard:

- **R1 — distinct operations collapsed.** Equivalence was keyed on
  `result_text[:160]`. Handler messages are generic, so three `Edit` calls
  against three different files produced one signature and the guard stopped a
  model that was debugging correctly.
- **R2 — stopping mid-batch orphaned later calls.** The assistant message
  announced every call in the batch; returning part-way left a `tool_call` with
  no matching tool result, so the *next* provider request was malformed and the
  session could not continue.

---

## 2. Changed files

| File | Change |
|---|---|
| `core/tools/arguments.py` | **New** shared module (F2): `ParseFailure`, `ParsedArgs`, `parse_arguments`, `validate_arguments`, `prepare_arguments`, `error_text`; `FailureSignature`, `RepeatTracker`, `ExecutionRecord`, `ExecutionLog`, `operation_identity` |
| `core/tools/registry.py` | `ToolResult`; `Tool.execute`; every work-performing tool returns status + `failure_kind` + structured `outcome` (F4) |
| `runners/deepinfra.py` | Refuse before dispatch (F1+F2); record execution (F4); repeat bound (F3); drain stopped batches (R2) |
| `runners/fireworks.py` | Same — previously a verbatim third copy of the parse function |
| `runners/local.py` | Same |
| `tests/test_tool_arguments.py` | 60 tests: parsing, validation, dispatch refusal, equivalence, bounded repetition |
| `tests/test_tool_dispatch_integrity.py` | 60 tests: the same properties driven through each runner's **real** tool loop |
| `docs/spec/clm-m2-tool-lifecycle-assessment.md` | Governing document, verbatim from `99caf3c` |
| `docs/spec/clm-m2-execution-evidence-handoff.md` | Source-level findings for the deferred AgentDB work; two claims corrected (see §7) |

No schema change. `required` and `type` were already declared in every tool's
schema and were previously decorative; validation now consumes that existing
data.

---

## 3. Requirement coverage

### F1 — an invalid operation must not produce a side effect

**As specified:** add `if "content" not in args` to `_make_write`, same for
`_make_edit` (assessment §8, "~8 lines").

**As implemented:** the check lives in `validate_arguments`
(`core/tools/arguments.py`), driven by each tool's declared `required` array,
and is applied by the dispatcher *before* the handler is reachable. This is a
deliberate departure from the suggestion, for two reasons:

- it covers **every** tool rather than two hand-picked handlers, so a future
  tool with a required argument inherits the guard instead of silently lacking
  it;
- it keeps the invariant "refused operations cannot have side effects" in one
  place, rather than a precondition that each handler must remember to repeat.

**Verified:** `Write.execute({"file_path": "x"})` called *directly* still
creates a zero-byte file — the handler is unchanged and still permissive. The
protection is at dispatch: `prepare_arguments` returns
`MISSING_REQUIRED` and the handler is never invoked. This is asserted through
the real loop for all three providers
(`test_missing_required_argument_never_reaches_the_handler`, with a `SpyTool`
asserting `calls == []`).

> **Note for the reviewer.** The guard does not depend on handler discipline.
> If any future code path called `handler()` directly it would still write the
> empty file. That is a deliberate boundary: handlers are the untrusted,
> permissive layer; the dispatcher is the enforcing one.

### F2 — a parse failure must be distinguishable

`ParsedArgs(ok, args, failure, message)` with a five-member `ParseFailure`
enum: `ABSENT`, `MALFORMED`, `NOT_AN_OBJECT`, `MISSING_REQUIRED`, `WRONG_TYPE`.
The three verbatim copies of `_safe_json_args` in the runners are replaced by
one shared implementation.

Verified: `''`, `'{}'`, `'not json'`, `'[1,2]'` and `'{"file_path": 123}'` now
produce five distinct, model-readable messages instead of `{}`.

### F3 — bound consecutive equivalent failures

`RepeatTracker` + `FailureSignature`, `MAX_IDENTICAL_FAILURES = 3` (the
incident made 15). A success resets the streak; a different operation or a
different failure kind does not count as a repeat.

**Equivalence definition (the subject of R1).** Two failures are equivalent
only when the **same tool**, the **same structured `failure_kind`**, and the
**same operation** — where the operation is
`operation_identity(validated_args)`: sorted, JSON-canonical, order-independent.
Failure *text* is not an input.

**Refusals are keyed separately (a subtlety found while fixing R1).** Keying on
validated arguments alone *unbounds* refusal spirals: a refused call carries
whatever partial payload the model happened to send, so `Write({file_path})`
and `Write({content})` look like two different operations and the streak resets
forever — precisely the D-4 pattern this guard exists to stop. `FailureSignature.build`
therefore keys **refused** calls on the failure mode (`<refused:missing_required>`)
and **executed** calls on the real operation.

Both directions are covered:
- distinct targets with byte-identical failure text → never stopped
  (`TestDistinctOperationsAreNotCollapsed`, 3 tests × 3 providers);
- identical operation → stops at exactly 3
  (`test_identical_operation_still_stops`, 3 providers);
- differently-broken refusals → still bounded
  (`test_differently_broken_refusals_are_still_bounded`, 3 providers).

**Regression risk I checked:** a model legitimately re-running the same failing
command across separate *turns* is unaffected — the tracker is per-client and
reset by any success, so the bound applies within one tool loop only.

### F3 / R2 — a stopped batch must leave valid history

When the guard ends a turn mid-batch, every remaining `tool_call` is answered
with a `SKIPPED:` result. They are **not executed**: `_skip_remaining_calls`
appends a `tool` message and records the call as `status="skipped"`,
`failure_kind="loop_stopped"`, `executed=False`.

Verified for all three providers:
- every `tool_call` has exactly one matching result
  (`test_every_tool_call_has_exactly_one_result`);
- the handler ran only `MAX_IDENTICAL_FAILURES` times
  (`test_remaining_calls_are_recorded_as_skipped_not_executed`);
- the model is told the calls were skipped (`test_the_skipped_results_say_so`);
- the history a subsequent request is built from has no unanswered call
  (`test_the_next_request_is_well_formed`).

> **Honesty note.** In the guarded path the turn ends, so the runner does not
> itself issue a further provider request — `test_the_next_request_is_well_formed`
> asserts on the **history** a next request would be built from, not on a
> literal second HTTP call. A test that forced a second call would be testing
> the loop's exit condition, not message pairing.

### F4 — record execution status

`ToolResult(text, status, failure_kind, outcome)` is returned by **the same
invocation that did the work**. `ExecutionRecord(tool_call_id, tool, status,
failure_kind, executed)` is written to a bounded in-memory `ExecutionLog`
(capped 500), keyed by `tc["id"]`.

Two designs were rejected and are documented in the commit message:
- `outcome(args)` as a second callable — would re-execute every command to learn
  its exit code, doubling side effects;
- `Tool.last_outcome` — per-*tool* state, so it went stale after a refused call
  and was overwritten by overlapping invocations.

Provider messages are unchanged: after a turn, the archived tool message carries
exactly `['content', 'role', 'tool_call_id']`
(`test_provider_messages_carry_no_execution_metadata`).

---

## 4. Verification

**Focused (M2):**
```
python -m pytest tests/test_tool_arguments.py tests/test_tool_dispatch_integrity.py -q
144 passed
```

**Full suite:**
```
python -m pytest tests/ -q
1540 passed, 3 skipped
```

The 3 skips are pre-existing and unrelated to this milestone.

Progression: `d0f95ea` 1486 → `e4f1843` 1516 → re-review head 1540.
The +24 at re-review are the three findings' coverage (§10).

**Independent reproductions run during implementation** (not committed as
tests, but they are how R1 and R2 were found):

| Scenario | Before | After |
|---|---|---|
| 3 `Edit` calls, different files, identical failure text | guard trips at 3 | all run, never trips |
| 3 differently-broken `Write` refusals | never trips (unbounded) | trips at 3 |
| 5-call batch, identical operation | `c4`, `c5` orphaned | both `SKIPPED`, paired |
| 5-call batch, distinct operations | guard trips (wrongly) | all 5 run |

---

## 5. Deviations from the specification

1. **F1 implemented at dispatch, not in the handlers** (§3). Broader than
   specified; reason given above. Preserves the specified outcome and extends
   it to every tool.
2. **`FailureSignature.build` splits refused vs executed equivalence.** Not in
   the assessment — a correction to the assessment's implicit assumption that
   "the arguments" always identify the operation. For a *refused* call they
   identify only what the model happened to omit.
3. **`operation_identity` is a new public function.** Needed because
   equivalence is now a property of validated arguments; kept in the shared
   module so all three runners agree.

---

## 6. Scope exclusions (verified absent)

Confirmed not present in this diff:

- **Passive AgentDB observation hooks** — `record_turn_context` /
  `finalize_turn_async` call sites are untouched; `files_written` is still the
  literal `[]`.
- **Durable outcome storage** — `ExecutionLog` is in-memory only; no history
  format change.
- **Consolidation checkpoints** — no summariser change.
- **Archive rotation / retention** — untouched.
- **CLM M1 modules** — no change to `core/context/*`.
- **Workflow/orchestration** — `AGENTGATE_WORKFLOWS_ENABLED` behaviour unchanged.

`docs/spec/clm-m2-execution-evidence-handoff.md` documents what a *future*
integration would need. It makes no claim that the wiring exists.

---

## 7. Corrections made to prior artifacts

`docs/spec/clm-m2-execution-evidence-handoff.md` contained two claims that did
not survive checking against the source. Both corrected at `08d2522`:

1. **`files_written=[]`** was described as though partial wiring had landed. It
   is still a literal in all three runners. Restated as "no write evidence was
   collected"; the unwired path is now marked as not done in this milestone.
2. **"Full assistant response: available, then truncated"** — claimed the
   reflection is discarded and only `key_fact` (120 chars) survives. It is not:
   the same `response_text` is passed unsplit to
   `finalize_turn_async(model_response=...)`. What is actually lost is the
   *association* between the reflection and the specific tool calls. Section
   retitled and the table row corrected.

All line references in that document were re-checked against the tree
(`_record_execution` at 1446, `_extract_files` at 110,
`files_written=[]` at 2164/1428/1436).

A pre-existing test asserted the *unbounded* refusal behaviour
(`test_different_invalid_calls_keep_going`, which sent four differently-broken
`Write` calls and required the loop to keep going). It encoded the defect that
R1's fix initially reintroduced. It is replaced by
`test_a_different_failure_kind_keeps_going` (a genuinely different failure kind
resets) plus `test_differently_broken_refusals_are_still_bounded` (varying the
partial payload does not defeat the bound). The debugging intent of the
original test is preserved; its incorrect premise is not.

---

## 8. Open questions requiring a human decision

1. **Is `MAX_IDENTICAL_FAILURES = 3` right for refusal spirals specifically?**
   Executed failures at 3 is well justified by the incident. A model that
   omits a required argument three times in a row under different tools might
   be better served by a hint than by a stop. Not changed — the assessment's
   bound is honoured as specified.
2. **Should `executed=False` records surface to the model?** Currently the model
   sees `SKIPPED: ...` text only. The structured distinction exists in
   `ExecutionLog` but nothing reads it yet. Left for the AgentDB milestone.
   *(The flag itself is now recorded correctly — see §10, finding 3.)*
3. **Should the F1 guard also apply to `Read` on a missing file?** Currently a
   missing file is a handler-level failure (`read_error`), not a refusal. That
   seems right — it is a real operation that failed — but it is a judgement
   call worth confirming. **Left in place at re-review** as instructed.

---

## 9. Handoff

**Review candidate: pending — committed at the head of PR #61 after the
re-review fixes (§10).**

`d0f95ea` is preserved in history as the pre-regression-fix state;
`125aa56` is the F3 regression fix; `57bf981` adds the governing document;
`08d2522` corrects the evidence handoff; `e4f1843` is the head as first
submitted for review.

The reviewer is asked to judge against F1–F4 in
`docs/spec/clm-m2-tool-lifecycle-assessment.md`, not against the AgentDB
backlog. **A milestone recommendation is not specification closure
authorization** — CLM M1 is delivered and merged; M2 scope is not complete, and
closure remains a separate, explicitly authorized act.

---

## 10. Re-review follow-up — three findings fixed

Independent review of `e4f1843` raised three defects. All three were
**reproduced on the reviewed head before any change**, and each new test was
confirmed to fail against `e4f1843` and pass with the fix. All three fixes are
applied identically to DeepInfra, Fireworks and Local.

### Finding 1 — an interrupted batch was not persisted

**Defect.** The guard ended the turn by yielding a terminal `ResultMessage` and
returning, and that was the **only** exit path in the tool loop that did not
call `session_store.save`. The completion-error path saves
(`receive_response`, the `if error:` branch) and the no-tool-calls path saves.
So the skipped results added by `_skip_remaining_calls` existed only in memory:
a restart, or a fresh client on the same session, reopened a transcript whose
assistant message announced calls with no results — the same malformed history
the skip logic exists to prevent, merely deferred to the next process.

Reproduced: after a stopped 4-call batch the in-memory transcript had four
paired results, and the session file did not exist at all.

**Fix.** `self.session_store.save(self.session_id, self.messages)` immediately
after `_skip_remaining_calls`, before the terminal yield.

**Tests** (`TestInterruptedBatchIsPersisted`, 3 × 3 runners):
- `test_the_stopped_transcript_is_on_disk` — the persisted transcript has every
  announced call id paired with exactly one result.
- `test_a_fresh_client_resumes_without_a_graceful_disconnect` — a new client is
  built on the same history directory with **no** `disconnect()` call, then
  `connect()`ed; the resumed history has no unanswered calls. This is the
  strongest form the review asked for.
- `test_skipped_handlers_never_run_on_resume` — handler invocation count equals
  `MAX_IDENTICAL_FAILURES`; skipped calls never execute on either path.

### Finding 2 — the retry streak leaked across turns

**Defect.** `RepeatTracker` is created once per client and reset only by a
*success*. A turn that ended at the limit therefore left the counter sitting on
it, and the next user turn began already exhausted: its first failure tripped
the guard and the model got **zero** retries, permanently, for the rest of the
session.

Reproduced: turn 1 made 3 handler calls and stopped; turn 2 with the same
operation made 0.

**Fix.** `self._repeat_tracker = RepeatTracker()` at the top of `query()` — the
user-turn boundary. The three-failure limit is unchanged and still applies
*within* a turn.

**Tests** (`TestRetryBudgetIsPerTurn`, 3 × 3 runners):
- `test_a_new_turn_gets_a_fresh_budget` — turn 2 gets the full budget for the
  same operation.
- `test_the_limit_still_holds_within_one_turn` — the per-turn bound still bites;
  the reset did not weaken it.

> **Test-fixture note.** The first version of this test queued a closing text
> reply after each batch. Because the guard *ends* turn one, that reply is never
> consumed, which shifted the queue and made turn two read a no-tool-calls
> message — a fixture bug that looked exactly like a product bug. The fixture
> now queues only what is actually read, and `_batch` takes a `prefix` so call
> ids are unique across turns (two batches both using `c1..cN` made a later
> turn's results look like they already answered the earlier turn's calls).

### Finding 3 — `executed` was never passed to the structured log

**Defect.** `_record_execution` declares `executed: bool = True`, and every call
site omitted it. The runner *computed* `_executed` (used for F3's
refused-vs-executed equivalence) but never forwarded it, so a call refused
during validation — no handler, no side effect — was recorded exactly like one
that ran and failed.

Reproduced: `Write({"file_path": "t.py"})` with `handler ran: 0` produced
`status=failed kind=missing_required executed=True`.

**Fix.** Pass the existing flag: `executed=_executed`. No new state; the runner
already had it.

**Tests** (`TestExecutedFlagIsRecorded`, 3 × 3 runners):
- `test_a_validation_refusal_is_recorded_as_not_executed` — `executed is False`,
  and the spy confirms the handler never ran.
- `test_a_handler_that_ran_and_failed_is_recorded_as_executed` —
  `executed is True` for a real execution failure, so the flag is not simply
  always false.
- `test_an_unknown_tool_is_recorded_as_not_executed` — a third non-execution
  path is classified correctly.

### Regression risk checked

`executed` now distinguishes refusals from executions. F3 **already** used
`_executed` for `FailureSignature.build(refused=...)`, so the equivalence
behaviour is unchanged — the fix records a fact the guard already relied on.
No attempt-limit token was introduced in the tracker or in dispatch.

### Preserved from the reviewed head

- Alternating incomplete payloads still reach the failure limit
  (`test_differently_broken_refusals_are_still_bounded`, 3 runners).
- Distinct executed operations still continue despite byte-identical failure
  text (`TestDistinctOperationsAreNotCollapsed`, 3 tests × 3 runners).
- Provider message shape unchanged — `['content', 'role', 'tool_call_id']`
  (`test_provider_messages_carry_no_execution_metadata`).
- History format unchanged — `core/history.py` untouched.

### Still deferred (verified absent from this change)

AgentDB observation wiring (`record_turn_context` / `finalize_turn_async` call
sites untouched; `files_written` still the literal `[]`) and durable execution
logging (`ExecutionLog` is still in-memory; `core/tools/arguments.py` not
modified by this follow-up).

### Left in place for review

The three items the previous review was asked to hold: the
`MAX_IDENTICAL_FAILURES = 3` threshold, the provider message shape, and the
`Read`-on-missing-file classification (`read_error`, not a refusal).
