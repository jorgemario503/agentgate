# Execution-evidence handoff — what the host can actually observe

**Scope:** how much of a tool execution the host can observe, and what a consumer
may safely do with it. Written for the passive AgentDB integration, which remains
**unbuilt**; §7–§11 record the one consumer that did ship — DeepInfra's
`failure_index` — and the defects that shaped it. No AgentDB changes are made here.

**Status at a glance:**

| Section | State |
|---|---|
| §1–§6 host observability, `files_written`, prose-extracted paths | findings only; no consumer yet |
| §7 proposal, §8 what shipped (PR #63) | **delivered**, DeepInfra only |
| §9–§11 review follow-ups | **delivered**; each records a defect reproduced before fixing |

Durable execution evidence (persisting `ExecutionLog`), passive AgentDB observation
and everything in §3 remain **deferred** — see the end of §11 for the reopening
conditions.

---

## 1. Structured outcomes are available in memory, keyed by tool-call ID

`ExecutionRecord(tool_call_id, tool, status, failure_kind, executed)` is
recorded by `_record_execution` immediately after the `tool` message is
appended (`runners/deepinfra.py:1446`), keyed by `tc["id"]`.

`status` comes from the invocation that did the work (`ToolResult`), not from
reading the result text. For Bash it is the real process exit code; for Edit
and the other file tools it is a structured failure kind (`no_match`,
`ambiguous_match`, `write_error`, …).

## 2. It does not persist — and the archive has no suitable write point today

Verified: after a turn, the archived tool message carries exactly
`['content', 'role', 'tool_call_id']`. The `ExecutionRecord` lives only in the
per-client `ExecutionLog` (in-memory, capped at 500, lost on restart).

The history store is a plain JSON message list (`core/history.py:65`). The record
cannot ride on the `tool` message — that shape is the provider request (see §6).
Persisting it therefore needs **some** write point the current format does not
offer; which one is a design decision, not something section 2 settles. **Reuse
is therefore not yet possible**: there is a write *site* but no write
*mechanism*.

## 3. `files_written=[]` means "no write evidence was collected"

This is the important correction. All three runners pass a literal empty list
(`deepinfra.py:2164`, `fireworks.py:1428`, `local.py:1436`). Nothing ever
populates it — not the tool layer, not the middleware.

It must therefore be read as **"the host never asked"**, never as a claim that
no writes happened. A turn that writes a file without naming it reports
nothing here, and `[]` is indistinguishable from a turn that genuinely wrote
nothing.

Worse, the sibling field is also not tool evidence: `files_read` comes from a
**regex over the assistant's prose** (`_extract_files`, `deepinfra.py:110`):

| assistant text | reported "files" |
|---|---|
| `"I edited /tmp/a.py and wrote /tmp/b.py"` | two files |
| `"Done."` | none |
| `"The file src/x.py was updated"` | `src/x.py` |

So a turn that writes a file without naming it reports nothing, and a turn that
merely mentions a path reports it.

A real signal exists and is still unwired: `Write`/`Edit` return
`outcome={"path": ..., "bytes_written"|"matches": ...}`, and F4 records it in
`ExecutionLog`. Passing that list into `record_turn_context` would replace the
literal with evidence. **That wiring is not done in this milestone** — the
literal above is unchanged.

## 4. Permission decisions: the decision is recorded, the reason is not

`append_audit_log` records `{tool, target[:500], decision}` where decision is
one of `blocked`, `deny_rule`, `policy_allow`, `auto_allow`, `allow`, `deny`,
`answered`, `error`.

The human-readable `description` (`_describe_tool_call`) is shown in the prompt
and **not** logged. An observer can therefore learn *that* a call was asked
about and *what the answer was*, but not *why* it was asked.

`description` describes the **call**, never the model's intent — it is built
from the arguments (`f"Run command:\n```{cmd[:800]}```"`). No hook in the code
carries the model's stated reason for wanting an action.

## 5. Full assistant response: shortened into `key_fact`, but NOT lost

At `deepinfra.py:2165` the *complete* `response_text` is in scope. Two things
are derived from it, one of them destructively:

* `key_fact` = `response_text[:120].split(".")[0]` — the first sentence only;
* `files` — the prose regex above.

The important correction: **the full text is not discarded.** `key_fact` is a
*summary* written into `record_turn_context`, but the same `response_text` is
passed unsplit to `finalize_turn_async(model_response=response_text, ...)`
(`deepinfra.py:2068`, called from `deepinfra.py:2168`). A passive observer that
reads `model_response` therefore sees the whole reflection; only the
`record_turn_context` view is truncated.

What is genuinely lost is the *association*: `key_fact` and `files` are
flattened into per-turn metadata with no link back to the specific tool calls
they describe, so a consumer cannot attribute a stated intent to the operation
it motivated.

## 6. What this means for the integration

| signal | available at | currently persisted | hook cost |
|---|---|---|---|
| intent (tool + args) | permission callback | target truncated to 500 | none — already in scope |
| permission decision | `append_audit_log` | yes | none |
| permission *reason* | `_describe_tool_call` | **no** | one extra audit field |
| operation outcome | `ToolResult` | **no** (memory only) | needs a persistence point |
| files written | `Write`/`Edit` outcome | **no** (literal `[]`) | pass the list through |
| full reflection | `response_text` | **yes**, via `finalize_turn_async` | none; `key_fact` is the truncated copy |

None of these requires a new model-facing tool, a prompt change, or an
inference call. The gaps are all in what the host *forwards*, not in what it
*knows*.

**Blocking prerequisite:** outcome persistence. Until a record survives restart,
an observer would be recording a per-session guess.

---

## 7. Decision — one consumer needs this now: `failure_index`

**Status:** **implemented on DeepInfra** (this section updated from proposal to
record of what shipped). The proposal below is kept, with a *What shipped*
section at the end recording the three places the implementation differs from it.

Section 6 named "outcome persistence" as the blocking prerequisite for a
passive AgentDB observer. This section records a *different* consumer, found by
tracing the current code, that does **not** need persistence — and therefore is
not blocked by it.

### The consumer

`failure_index` is an existing model-facing tool (`core/tools/registry.py:374`,
description at `:376`) that lists failures recorded earlier in the session so the
model can check whether an approach already failed before retrying. It is backed
by `build_failure_records` → `FailureIndex`
(`core/context/projection.py:1024`, `:908`).

The same classification feeds three other decisions:

| Consumer | Site | Decision it changes |
|---|---|---|
| `failure_index` tool | `projection.py:1073` | whether a failure is reported to the model at all |
| Unresolved-failure protection | `projection.py:322` | whether a tool result is protected from reduction |
| Checkpoint failure digest | `projection.py:699` | which failures survive into the digest |
| `PreparedArchive.failure_flags` | `projection.py:1267` | per-message failure flag used across reduction levels |

**Who consumes it:** the model, within the same turn, through `failure_index`;
and the reduction machinery, when deciding what it may not discard.

**What they do differently:** a result classified `failed` is reported to the
model as an unresolved failure *and* is protected from context reduction. A
result classified `ok` is neither.

### The gap, verified in the current code

Classification is by **text marker**, not by outcome:
`_is_failure_result` (`projection.py:266`) lowercases the tool message and looks
for members of `FAILURE_MARKERS` (`projection.py:61`): `traceback`, `error:`,
`fatal:`, `command not found`, `[exit `, `denied:`.

Both directions are wrong, and both were reproduced on `origin/main`:

**False positive — a passing command recorded as an unresolved failure.**
A `Bash` call that exited 0 but whose output quotes an error from a fixture:

```
messages: Bash("pytest tests/") -> "1 passed\n[fixture] error: expected 2 got 3"
failure_index returns: 1 recorded failure ... status=unresolved
ground truth:          exit code 0 -> succeeded
```

The model is told a command failed that succeeded, and the result is protected
from reduction.

**False negative — a real failure invisible to the model.**
An `Edit` that returned `failure_kind="no_match"` with text carrying no marker:

```
messages: Edit(...) -> "Could not apply the change."
failure_index returns: "No consolidated failures are recorded for this session."
ground truth:          status=failed, failure_kind=no_match
```

A `Bash` call reporting `1 failed, 3 passed` is likewise not classified as a
failure: the marker list has no way to express a non-zero exit that produced no
error-shaped prose.

**Fixtures do not cover this.** `tests/test_context_failure_discovery.py` builds
every failure turn with `content=f"Traceback: migration {i} failed on table
invoices_{i}"` — the marker is always present, so the text path never
disagrees with the outcome. No test asserts a *successful* result whose content
contains a marker, or a *failed* result whose text lacks one. That is why the
gap is invisible today.

### Where the evidence already exists

`ExecutionRecord(tool_call_id, tool, status, failure_kind, executed)` is keyed by
the same `tool_call_id` the archive uses, and is recorded at dispatch
(`runners/deepinfra.py:1080`) — the `status` there is the real exit code or the
handler's structured failure kind, not prose.

The consumer and the evidence sit on the **same object in the same turn**:
`_failure_index_source` reads `holder_client.messages`
(`runners/deepinfra.py:1837`, `:1850`), and `holder_client._executions` is the
`ExecutionLog` on that same client. No new persistence, no new boundary.

### Does the consumer need it after a restart? No — and it must not get it from the archive

`ExecutionLog` is in-memory and is **not** rebuilt by `connect()`
(`runners/deepinfra.py`: `connect` only loads `self.messages`). After a restart,
`failure_index` therefore falls back to the text classifier — the designed behaviour,
not a defect.

That is acceptable because the tool's described use is "check whether it
*already* failed" within a session, and the reduction decisions it informs are
made per request from the live archive.

The archive **cannot** carry it, either: each `tool` message is asserted to hold
exactly `{role, tool_call_id, content}`
(`tests/test_tool_dispatch_integrity.py`, `test_provider_messages_carry_no_execution_metadata`)
because the archive list *is* the provider message list. Adding an execution
field there would change the provider-facing shape — an invariant F4
deliberately preserved. A durable record therefore needs a carrier other than
the `tool` message; the design of that carrier is open (§12), and section 2
describes only the constraint, not the solution.

### Proposed smallest change

One optional parameter threaded through the existing in-process boundary:

1. `_is_failure_result(message, executions=None)` — when an
   `ExecutionRecord` exists for `message["tool_call_id"]`, return
   `record.status == "failed"`; otherwise fall back to today's marker scan.
2. `protected_indices`, `build_failure_records` and `prepare_archive` accept an
   optional `executions` mapping and pass it down.
3. `_failure_index_source` (`runners/deepinfra.py:1837`) passes
   `holder_client._executions` as that mapping. The other two runners need the
   same one-line change if `failure_index` is enabled there.

No new module, no new persisted state, no AgentDB involvement, no schema change.
The fallback preserves current behaviour wherever no record exists — including
after a restart, and for archives constructed in tests.

**Prototyped against the real matcher:** the passing-command case flips
`True → False`, the no-marker-failure case flips `False → True`, and with no
record supplied both reproduce today's answers.

### Proposed acceptance test

One deterministic fixture, no model calls, in
`tests/test_context_failure_discovery.py`:

> **`test_a_successful_command_quoting_an_error_is_not_a_failure`**
>
> Build an archive whose `Bash` call returned `"1 passed\n[fixture] error:
> expected 2 got 3"` with an `ExecutionRecord(status="ok")` for that
> `tool_call_id`. Assert `build_failure_records(..., executions={...})` returns
> **no** record for it, and that `failure_index` reports none. Assert the same
> archive without the record still yields one (fallback preserved). A mirrored
> case asserts a `status="failed"` record with marker-free text **is** returned.

### Scope note

Unchanged by this finding: `files_written=[]` is still missing evidence and
paths extracted from assistant prose are still *mentions*, not reads (section 3).
Those feed `record_turn_context`, whose consumer is the deferred AgentDB
integration — not `failure_index`. The two gaps are separate and should not be
fixed together.

### What this does not do

It does not wire AgentDB observation, does not persist `ExecutionLog`, and does
not change the provider message shape. Managed guidance, learned search,
automated distillation and same-session recovery keep their existing reopening
conditions (`handoff/master-spec-tool-first-memory.md`,
`handoff/continuity-slice-spec.md`).

---

## 8. What shipped — structured evidence for `failure_index`

**Runtime change, DeepInfra only.** Three places where the implementation
differs from the proposal in §7, each for a reason found while implementing.

### 8.1 A lookup on the bounded log, not a dict

`ExecutionLog.outcome_kind(tool_call_id)` (`core/tools/arguments.py`) returns
`"ok"`, `"failed"`, `"skipped"`, or `None`. `outcome_for()` is the boolean form.

It answers only when the record can be **matched unambiguously** and **actually
describes an outcome**. It declines (`None`) when:

* no record exists for the id — a text-only handler, an archive from a previous
  process, or a record the bounded log has already evicted;
* **more than one** record shares the id — guessing is worse than declining;
* the status is not a real verdict (only `"ok"` / `"failed"` answer).

The bound is the log's own: eviction is a decline, not a wrong answer.

### 8.2 Skipped is a third answer, not a missing one

The proposal said a skipped call yields "neither a failure nor a success" and
let it fall through to `None`. **That was wrong in practice.** `None` means
"no structured answer", so the caller falls back to the text scan — and the
skip notice (`"SKIPPED: tool loop stopped"`) contains no failure marker, so the
text scan reads it as a *success* and clears the real failure behind it.
Reproduced before the fix: a skipped retry marked an open failure
`resolved=True`.

`outcome_kind` therefore returns `"skipped"` explicitly, and `_result_failed`
treats it as neither — **without** consulting the fallback. Skipped is known
not to count, which is different from unknown.

### 8.3 A success resolves only a *later* failure

The proposal assumed this already held. It did not. `successes` was a
`set[tuple[str, str]]`, so `resolved` was pure membership: a success at index 3
cleared a failure at index 9. Only the failure-then-success order was tested.

This is a **pre-existing bug on `origin/main`**, independent of structured
evidence, and it contradicts the docstring's own promise ("it never hides a
failure that is still open"). Successes are now recorded with their index and a
failure is resolved only by a success at a strictly greater index.

### 8.4 What changed, precisely

| File | Change |
|---|---|
| `core/tools/arguments.py` | `ExecutionLog.outcome_kind` / `outcome_for` (added) |
| `core/context/projection.py` | `build_failure_records(..., executions=None)`; `_result_failed` helper; success positions instead of a set |
| `runners/deepinfra.py` | `_failure_index_source` passes `holder_client._executions` |
| `tests/test_context_failure_discovery.py` | 13 tests, driven through the real `failure_index` handler |

**Not changed:** `protected_indices` (`projection.py:322`), the checkpoint
digest (`:699`), and `PreparedArchive.failure_flags` (`:1267`) keep the text
classifier. The runtime change is confined to the `failure_index` path, so
context-reduction behaviour is untouched. Provider message shape, history
format, and the AgentDB integration are also unchanged — an empty or absent log
behaves exactly like `origin/main`.

### 8.5 Verification

Driven through `_make_failure_index` — the handler the model actually calls:

| Case | Legacy text | With structured records |
|---|---|---|
| Bash exit 0, output quotes an error | reported as failure | **omitted** |
| Edit `no_match`, marker-free text | invisible | **reported** |
| Skipped retry after a real failure | failure cleared | **failure kept** |
| Success *before* a failure | failure cleared | **failure kept** |
| Success *after* a failure | failure resolved | failure resolved |
| No records / empty log | text scan | **identical to legacy** |

Fail-first confirmed: the 13 new tests fail against unmodified `origin/main`
(the `executions` parameter does not exist), and the two behavioural gaps were
reproduced directly against the legacy function — skipped-retry and
earlier-success both returned `resolved=True` where `False` is correct.

Suite: 1553 passed, 3 skipped (was 1540; +13 are these tests).

### 8.6 Still deferred, unchanged

`files_written=[]` remains missing evidence and prose-extracted paths remain
*mentions* (§3). Those feed `record_turn_context`, whose consumer is the
deferred AgentDB integration. `ExecutionLog` is still not persisted; after a
restart `failure_index` uses the text classifier, which is the accepted
behaviour in §7. Reopening conditions for both are in §12.

Local and Fireworks need the same one-line wiring if `failure_index` is enabled
there; neither builds a `failure_index` tool today.

---

## 9. Review follow-up — three findings, and the root cause behind two of them

Independent review of PR #63 (`5101536`) raised three defects. All three were
reproduced before being fixed. Finding 2's investigation uncovered a fourth,
pre-existing defect that is the actual reason two of the findings existed.

### 9.1 A text-only handler was recorded as a success

**Defect.** `_run_handler` (`runners/deepinfra.py`) falls back to
`ToolResult(text=await asyncio.to_thread(tool.handler, args))` for a tool with
no `execute`. `ToolResult.status` defaults to `"ok"`, so **every** call to such
a tool was recorded as a success regardless of what it returned.
`tool_result_read` is exactly that shape: on an unavailable artifact it returns
`"ERROR: artifact not accessible for this session."` — and `failure_index`
reported nothing.

Reproduced through dispatch: the recorded status was `ok` and `failure_index`
said "No consolidated failures are recorded for this session."

**Fix.** `TEXT_ONLY_STATUS = "text_only"` (`core/tools/arguments.py`) marks the
wrap site. `outcome_kind` returns `None` for it, so consumers fall back to the
text classifier — the behaviour that existed before structured evidence was
added. DeepInfra only: it is the only runner that consumes these records, and
applying the marker where nothing reads it would leave three runners
half-consistent.

**Test.** `test_a_text_only_handler_error_is_listed_through_the_wiring` drives
a real DeepInfra turn with a handler-only tool and asserts on the record
**dispatch created**, not a hand-built one — the defect is in what dispatch
writes, so a hand-built record cannot catch it.

### 9.2 An id collision was not detected

**Defect.** `outcome_kind` checked for duplicates only *within the log*. But a
call id is unique only within one assistant message, while the archive spans
many, so a retained older failure can share an id with a newer success. With
one record in memory the match looked unambiguous and the newer success cleared
the older failure.

**Fix.** `outcome_kind(..., transcript_occurrences=None)` declines when the
archive holds the id more than once. The caller passes the count it observed.

### 9.3 — and the root cause both 9.1 and 9.2 exposed: pairing was by id alone

**Defect (pre-existing, on `origin/main` before structured evidence).**
`build_failure_records` built `objectives[call_id]` from assistant messages, so
a repeated id **overwrote** the earlier call's arguments. An old failure was
then attributed to the *newer* call's operation, and a newer success resolved
it. Reproduced: a `migrate --step 1` failure was reported as
`objective='command=migrate --step 2'`.

This is why §9.2 could not be fixed by the ambiguity check alone — the older
failure had already been re-attributed before the check ran.

**Fix.** Pair positionally. A tool result answers the call that most recently
preceded it, which the transcript already encodes; the pass walks in order and
consumes each id's pending call. Fallback to the last known descriptor when a
result has no preceding call.

### 9.4 Resolution now uses operation identity

**Defect.** Resolution matched on `(tool, objective)`, and `objective` is the
60-char display preview built from `INTENT_KEYS` — for `Edit`, `file_path` only.
Two different edits to the same file shared an identity, so a successful one
resolved a failed one that never worked.

**Fix.** Match on the tool name plus canonicalised full arguments
(`operation_identity`, already used by the F3 repeat guard — the same question
asked by two consumers, so one answer). `objective` remains the display text
and is unchanged; the long form is only used for matching.

Verified: a successful edit differing in `new_string`/`old_string` does not
resolve; a byte-identical retry does.

### 9.5 What changed

| File | Change |
|---|---|
| `core/tools/arguments.py` | `TEXT_ONLY_STATUS`; `outcome_kind(..., transcript_occurrences=None)` |
| `core/context/projection.py` | positional call↔result pairing; operation-identity resolution; `occurrences` threaded to `_result_failed` |
| `runners/deepinfra.py` | `_run_handler` marks the text-only wrap |
| `tests/` | 12 new regressions, incl. two driven through DeepInfra dispatch |

**Unchanged:** `protected_indices`, the checkpoint digest and
`PreparedArchive.failure_flags` keep the text classifier, so context-reduction
behaviour is untouched. Provider message shape, history format and the AgentDB
integration are unchanged.

### 9.6 Verification

Fail-first against `5101536`, then pass with the fixes. The import of
`TEXT_ONLY_STATUS` fails to collect on the old head, so the behavioural proof
was taken through dispatch directly:

| Case | `5101536` | With fixes |
|---|---|---|
| `tool_result_read` error via dispatch | recorded `ok`; **suppressed** | recorded `text_only`; **reported** |
| older failure sharing an id with a newer success | cleared | preserved, unresolved |
| older failure keeps its own arguments | re-attributed to newer call | **own** arguments |
| edit differing only in `new_string` | resolved | **unresolved** |
| identical retry | resolved | resolved |

Preserved: skipped calls, chronological ordering, and absent-record fallback
all still pass. Suite: **1566 passed, 5 skipped** (was 1554; the 5 skips are 3
pre-existing plus 2 runner-scoped skips for the DeepInfra-only marker).

### 9.7 Still deferred

`files_written=[]` remains missing evidence and prose-extracted paths remain
*mentions* (§3); both feed `record_turn_context`, whose consumer is the deferred
AgentDB integration. `ExecutionLog` is still not persisted — after a restart
`failure_index` uses the text classifier, unchanged from §7.

---

## 10. Review follow-up at `cc5278d` — provenance vs. the guard, and batch-local pairing

Two regressions introduced by §9. Both reproduced on `cc5278d` before being
fixed; one regression each.

### 10.1 Outcome provenance was shared with the repeat guard

**Defect.** §9.1 stopped a text-only handler being recorded as `ok` by writing
`TEXT_ONLY_STATUS`. But the F3 repeat guard read the same field
(`if status == "ok": record_success() else: record_failure(...)`), so every
text-only call became a *failure* to the guard. Three successful
`lookup_directory` calls — a text-only handler that normally returns a path —
were recorded as three identical failures and the turn was stopped:

```
Stopped: tool 'lookup_directory' failed the same way 3 times in a row (execution)
```

**Fix.** The two questions are now separated at the source:

| question | field | values |
|---|---|---|
| provenance — did a handler supply a structured outcome? | `ExecutionRecord.status` | `ok` / `failed` / `skipped` / `text_only` |
| verdict for the repeat guard | derived at dispatch | `ok` / `failed` |

The record keeps the provenance `failure_index` needs. The guard takes
`status` directly for every path that already set it from structured facts
(a `ToolResult`, a refusal, a denial, a skip), and consults the text classifier
**only** for `text_only`. Deriving the guard's verdict textually for *every*
call would have lost the other paths' kinds — a refusal's `missing_required`
collapses to `handler_error`, and a `"SKIPPED: …"` notice reads as a success
(verified, then avoided).

Both directions are covered: three identical successful text-only calls
complete, and an `"ERROR: …"` from the text-only `tool_result_read` still
reaches `failure_index` through the text fallback.

### 10.2 Pairing was transcript-wide, not batch-local

**Defect.** §9.4 paired results with calls using a transcript-wide queue per
call id. A call announced and never answered in an older turn stayed in the
queue and claimed the result of a newer call that reused the id — so the newer
operation was reported under the older call's arguments:

```
turn 1: call c1 "migrate --step 1"   (never answered)
turn 2: call c1 "migrate --step 9"   -> result "Traceback: boom"
reported objective: command=migrate --step 1      (wrong turn)
```

**Fix.** Pairing is **batch-local**. The pending set is the calls of the single
assistant message that precedes the result group; a new assistant message
replaces it, so an unanswered call from an earlier turn is dropped rather than
carried forward. A result the current batch cannot account for is left
**unattributed** (empty tool and objective, and a neutral key that cannot
participate in resolution) instead of reaching back into an older turn.

The ambiguity check for structured records (`outcome_kind(...,
transcript_occurrences=…)`) is unchanged and still applies.

### 10.3 Verification

Fail-first against `cc5278d`, then pass with the fixes.

| Case | `cc5278d` | With fixes |
|---|---|---|
| 3 identical successful `lookup_directory` calls | guard **stops the turn** | all 3 complete |
| text-only `tool_result_read` error | reported | reported (unchanged) |
| unanswered older call + reused id | newer result claimed by **older** call | **newer** call |
| result with no call in its batch | attached to older turn | **unattributed** |

> The first regression test was initially **vacuous**: it used three *different*
> `name` arguments, which are different operations, so the guard never tripped
> on `cc5278d` either. It now repeats the identical call. Worth noting because
> the test passed on the broken head until that was corrected.

Rerun of the three original review cases — text-only fallback, reused ids with
results in both turns, distinct edits to the same file — all pass. The
skipped-call and chronological-resolution checks are unchanged and pass.

Suite: **1572 passed, 5 skipped** (was 1566; +6 regressions).

**Unchanged:** `protected_indices`, the checkpoint digest and
`PreparedArchive.failure_flags` (context reduction), the provider message
shape, the history format, and the AgentDB integration.

---

## 11. Review follow-up at `41ccb3c` — one pairing rule, applied everywhere

§10 fixed two regressions by making pairing batch-local, but left the rule
applied inconsistently. Three cases reproduced on `41ccb3c`:

| # | Case | On `41ccb3c` |
|---|---|---|
| 1 | An unmatched **success** resolved an unrelated unmatched **failure** | `resolved=True` |
| 2 | A same-id log record marked `ok` **suppressed** an unmatched error | 0 records |
| 3 | A result after a new **user message** claimed the previous turn's call | `tool='Bash'`, `objective='command=old --x'` |

### The rule

**A tool result may use structured execution evidence, or participate in
failure resolution, only if it pairs with a call in its own assistant batch.**

Three consequences, each closing one case:

* **A user message closes the batch.** A user turn bounds a logical exchange;
  a call left unanswered when the user speaks again belongs to a finished turn,
  and a later result must not reach back across that boundary. (§10 only
  replaced the batch on the next *assistant* message, so a result arriving
  after a user turn still found the old calls — case 3.)
* **An unmatched result uses the text classifier.** The log answers by call id,
  and the archive has not established that a given record describes *this*
  occurrence, so the log is not consulted. (§10 consulted it regardless — case
  2.) The rule is now applied at the point of use, not only at attribution.
* **An unmatched result never joins a resolution group**, and unattributed
  results each get a **unique** key. §10 gave them all one shared
  `\x00unattributed` key, so two unrelated unmatched results looked like the
  same operation and one resolved the other — case 1.

An unmatched result whose text indicates failure is still reported, as
**unresolved and unattributed**.

### Verification

Fail-first against `41ccb3c`, then pass with the fix. The two control cases
(matched pairing, and a matched success resolving a matched failure) pass on
both heads, so the rule does not disable ordinary resolution.

Earlier probes rerun unchanged: text-only fallback (2), repeat guard (2),
reused IDs and batch-local pairing (8), distinct edits (3), skipped-call and
chronological resolution (3).

Suite: **1577 passed, 5 skipped** (was 1572; +5 regressions).

**Patch confined to `build_failure_records`** — every hunk is inside it.
`protected_indices`, `prepare_archive`, `failure_flags`, `classify_context`
and `completed_execution_records` are untouched, so context reduction is
unchanged. Provider message shape, history format and the AgentDB integration
are unchanged.

---

## 12. Reopening conditions

Everything below is **deferred**. Each lists what would reopen it, so a future
reader can tell "not yet" from "not wanted".

| Deferred item | Reopened when |
|---|---|
| **Passive AgentDB observation** (§3, §6) | A **named consumer needs the evidence**. No consumer has been named. `files_written=[]` is still missing evidence and prose-extracted paths are still *mentions*; forwarding either is a decision for a consumer that wants it, not an obligation on AgentGate. |
| **Durable execution logging** (`ExecutionLog` persistence) | A **consumer needs the evidence after restart**. Today the log is in-memory and `connect()` rebuilds only messages, so after a restart `failure_index` uses the text classifier — accepted, not a defect. How the evidence would be carried is **open**: the sidecar and history-format options describe the constraints a design must respect, not a chosen solution. |
| **`failure_index` on Local / Fireworks** | Either runner enables the tool. Both would need the same one-line `_failure_index_source` wiring; neither builds it today. |
| **Structured evidence for context reduction** | The reduction classifier (`protected_indices`, the checkpoint digest, `failure_flags`) is deliberately left on text, because that path has no `ExecutionLog` in scope at projection time. Reopen only with a consumer that has the records to hand. |

The [SPEC-007 offline replay pilot](SPEC-007-agentdb-governed-memory/plan.md#m04-offline-pilot)
later verified that the saved evidence can reproduce the live `failure_index` verdicts on a
scripted session. The shipped runner still uses the fallback after restart.

Not in this document's scope, tracked in [`handoff/master-spec-tool-first-memory.md`](../../handoff/master-spec-tool-first-memory.md) and
[`handoff/continuity-slice-spec.md`](../../handoff/continuity-slice-spec.md): managed-guidance
activation, missing-handoff recovery, replay reduction, episodic deduplication,
`recall_session`, automated distillation, and learned search. Each keeps the reopening
condition recorded there.
