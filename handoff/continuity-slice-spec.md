# Session continuity slice — one handoff, only when needed

**Status:** cross-session exclusion (#51), exactly-once delivery of a retained handoff
(#52), and the episodic-recall audit (#53) are complete. Handoff *recovery* for a
re-created session remains deferred. See *Findings* for the audit outcome.
**Audit baseline:** AgentGate `main` after #52 with AgentDB 0.10.0.
See the [AgentDB setup](../README.md#agentdb-governed-memory--enabled-by-default) for the current dependency and recall policy.
**Predecessor:** legacy compaction persistence (#51).
**Runtime update:** CLM M1 (#56) now projects DeepInfra’s normal budgeted
provider request from an append-only transcript. That path skips the legacy
compaction callback. #52 still deduplicates legacy handoffs already in saved
transcripts.

**Delivered.**

| Piece | What shipped |
|---|---|
| Compaction persistence (#51) | Compaction callbacks no longer call the removed `checkpoint()`; the summary is written, and the compacted transcript keeps it. |
| **Cross-session exclusion (#51)** | `memory/compaction/summary/` is excluded from **generic recall on all four runners** (DeepInfra, Local, Fireworks, Claude) via `exclude_key_prefixes`. A summary written by one session cannot surface in another's prompt by the recall path. |
| Retained-handoff delivery (#52) | A handoff already in the transcript reaches the provider **exactly once** — one candidate, at the position a runner writes it, with a complete header ending its line. |
| Episodic-recall audit (#53) | Complete. Closed with no runtime change; see *Findings*. |

**Deferred — two outcomes, deliberately distinct.**

1. **Cross-session exclusion is shipped, not deferred** (row above). What remains is the
   complementary case: **recovering a missing handoff for the *same* logical session**.
   That needs the host to verify that session's identity — similar wording is
   insufficient, and a thread id is an address, not a session. Criterion 2's bounded
   handoff sits with it.
2. Replay reduction (criterion 4), storage recovery, `recall_session`, and
   managed-guidance activation.

Nothing below is in progress. Treat this document as the design of record to pick up
from, not as an active plan.

## Goal

At a resume point, give the model **one** bounded handoff when essential session state
is missing, and none when the retained transcript already carries it — while reducing
the repeated prompt text a resume currently re-sends.

## Baseline before #52 (measured, not assumed)

`build_resume_block()` describes the session and replays the **last two turns**
(`RESUME_TAIL_TURNS = 2`, `RESUME_MAX_CHARS = 4000`). These three fixtures were measured
on the pre-#52 code and are the **baseline this slice is judged against**:

| Scenario | Resume block | Repeats existing handoff | Turns replayed |
|---|---|---|---|
| In-progress turn, sufficient history | 618 chars | no | 2 |
| **Resume that already has a handoff** (compacted transcript) | **747 chars** | **yes** — resolved by #52 | 3 |
| Resume with essential state missing | 613 chars | no | 0 |

Two defects followed.

**1. The handoff could be duplicated — resolved by #52.** A compacted transcript
begins with a `[Summary of N earlier turn(s)…]` turn, and resume replayed the last two
turns *and* the digest, delivering the same objective, decisions and next step twice.
#52 recognises the retained handoff — one candidate, at the position a runner writes
it, with a complete header ending its line — and omits only that message. The digest is
left untouched when the handoff falls outside the replay window. Verified through the
runner: the retained handoff now reaches the provider exactly once.

**2. A resume with nothing retained still spends 613 characters** describing a
history file that contains no usable state, instead of supplying the one thing that
would help. **Still open** (criterion 2, bounded handoff).

## Design

**Detect equivalent state before adding anything.** A resume block is *equal* to
retained state when the transcript already contains a handoff that covers the same
session — recognised by the compaction summary turn, and by the resume block being
for the same logical session.

**One logical session, never a similarity match.** Two different questions, two
different rules:

* **Already in the transcript** — recognise it *there*, by position and header. A
  runner writes the handoff as a user-role message at the head of the compacted
  transcript, with one of two exact headers:

  ```
  [Summary of <n> earlier turn(s), compacted to save context]   deepinfra, fireworks
  [Summary of <n> earlier turn(s)]                              local
  ```

  A prefix match is not enough: a user can paste `[Summary of yesterday's meeting]`,
  and treating that as a handoff would suppress a digest that never repeated it.
  Skip only the handoff message — the turn keeps its ordinary user and assistant
  messages. Leave the digest alone entirely when the handoff falls outside the replay
  window, because then it never repeated it.
* **Recovered from storage** — require an **exact, trusted logical-session identity**.
  Similar wording is insufficient: two sessions can produce summaries that read alike
  while describing different work. A reused thread ID is also insufficient: thread ids
  are conversation addresses, permanent on Telegram and WhatsApp, so the same address
  routinely hosts many logical sessions. Recovery must match the identity written when
  the state was persisted, and that identity must come from trusted host state rather
  than from the summary's own text.

**Bounded handoff when nothing equivalent exists.** Objective, decisions, blockers,
next step — one block, within `RESUME_MAX_CHARS`.

**Redact what the transcript already holds.** When the transcript is intact, the
digest should not restate turns it can see. The file path and format stay, so the
model can read detail on demand; the replay is what gets dropped.

## Scope

In scope: resume-block selection (dedupe, bounded handoff, replay reduction) and the
persistence link it depends on.

Not in scope: a `recall_session` tool; changing *which* compaction summaries are
injected on resume (that is a separate decision, deliberately excluded from #51);
Claude's native resume path; model-facing memory mutation.

## Acceptance criteria

Deterministic fixtures, no model calls:

| # | Case | Expectation | Status |
|---|---|---|---|
| 1 | Resume whose transcript already carries an equivalent handoff | **zero** duplicate handoffs | ✅ delivered in #52 |
| 2 | Resume missing essential state | **one** bounded handoff covering objective, decisions, blockers, next step | ⬜ deferred |
| 3a | A summary written by one session must not surface in another's prompt via generic recall | **zero** cross-session recall | ✅ delivered in #51 — `memory/compaction/summary/` excluded on all four runners |
| 3b | Recovering a *missing* handoff for the **same** logical session, where only similar wording or a reused thread ID is available | **zero** recovery unless the host verifies the session | ⬜ deferred — needs a trusted logical-session identity |
| 4 | In-progress turn with sufficient history | no handoff added; resume text no larger than baseline | ⬜ deferred |

Measured per case: repeated context tokens, and whether objective / decisions /
blockers / next step survive.

## Order

1. ✅ **Compaction persistence** (#51) — delivered. Verified through actual compaction
   that the compacted transcript keeps its summary and AgentDB persists it.
1b. ✅ **Cross-session exclusion** (#51) — delivered. `memory/compaction/summary/` is
   excluded from generic recall on all four runners, so a summary written by one session
   cannot reach another's prompt by the recall path. This is the *exclusion* half; the
   *recovery* half remains open below.
2. ✅ **Dedupe of a retained handoff** (#52) — delivered for the in-transcript case and
   the in-progress/resume criteria. Recognition is position + a complete header ending
   its line; only that message is omitted, and the digest is untouched when the
   handoff falls outside the replay window.
3. ⬜ **Bounded handoff when state is missing** — criterion 2, and the recovery half of
   criterion 3b. Still open: a resume with nothing retained supplies no handoff today,
   and recovering one for the same logical session needs a host-verified identity.
4. ⬜ **Replay reduction** — criterion 4, measured against today's numbers above.
5. ✅ **Episodic-recall audit** — closed without a runtime change; see *Findings*.

## Open questions

- **What is the trusted logical-session identity?** The compaction summary turn is
  *content*, and content cannot distinguish two sessions that read alike. An explicit
  identity written alongside the persisted summary is what criterion 3 needs; where
  that identity comes from is the open question, because the thread id is an address,
  not a session.
- **`recall_session` remains unjustified.** It is specified only if the fixtures show
  older detail is still needed after a bounded handoff — no evidence of that yet, and
  the episodic-recall audit below added none.
- **Does episodic recall ever duplicate the transcript in a deployed target?** Not in
  the audited `budget_optimized` deployment, where capture is off. Reopening that
  question requires a deployment with response capture enabled *and* traces showing
  meaningful duplication — see *Findings* for what would need to change to filter it
  safely.

## Findings — pre-CLM episodic recall audit (closed, no runtime change)

**Question.** Does DeepInfra inject AgentDB episodic records whose content the agent
already has in its retained transcript?

**Audited deployment: response capture is disabled.** The effective `budget_optimized`
profile sets `auto_persist_response: false`, so the runner never writes an agent
response as an episodic record. Driving a four-turn session through the real
`run_prompt` path with a scripted provider produced **0 episodic records** in the store
and **0 recall blocks** in the outgoing request.

The live store's only episodic records are four `directory_tracking` entries under a
different agent id (`slack_assistant`), already excluded from injection by AgentDB's own
`_INJECTION_EXCLUDED_KEY_PATTERNS`. None reach the prompt.

**Duplication is real when capture is enabled.** Forcing `auto_persist_response: true`
and replaying the same four-turn session through the middleware, the agent's own prior
responses returned as recalled context: **304 of 1,077 recall characters (28%)** were
text the transcript already held. All four handoff fields — objective, decisions,
blockers, next step — were present in both the transcript and the recall block.

**Why recall was preserved rather than filtered.**

1. **In the audited path, history was trimmed after recall was assembled.** `_memory_parts` is built in
   `run_prompt`; `_trim_history()` and `_maybe_compact_history()` run later, inside
   `_call_deepinfra`. A turn can therefore be recalled for content the trimmed
   transcript no longer contains — a case where dropping the episode would *lose*
   state rather than duplicate it. Demonstrated: an old episode was recalled after the
   turn that produced it had fallen outside the retained history.
2. **AgentDB 0.10.0 response records lack a stable link to the transcript entry they
   represent.** A record carries `{response, captured_at, profile}` and a session id —
   no message id, no turn index. The only available signal is exact text matching,
   which mis-reads a tool result holding identical text as coverage.

With coverage unestablishable, the instructed default applies: preserve the episode.

**Reopening condition.** Reopen only if a target deployment enables response capture
**and** representative traces show meaningful duplication. At that point, evaluate a
stable message identifier against the messages in the actual provider request
after DeepInfra projection, or after trimming and compaction on the legacy path.
The append-only archive can retain a turn that the current request omits.

## Milestone close-out and the activation gap

**Closed.** Compaction persistence (#51), cross-session exclusion (#51), exactly-once
delivery of a retained handoff (#52), and the episodic-recall audit (#53) are complete
and merged. Nothing in this slice is in progress.

### What is live, stated precisely

Two exclusions exist and they are **not** the same width. Verified in
`core/context/recall_exclusion.py` (`middleware_kwargs`):

| Prefix | Excluded on | Why the difference |
|---|---|---|
| `memory/guidance/` | **DeepInfra only** — the other three pass `include_guidance=False` | Guidance carries a delivery policy that belongs to DeepInfra (#50). |
| `memory/compaction/summary/` | **All four runners** — DeepInfra, Local, Fireworks, Claude | A handover belongs to the session that wrote it, whichever runner reads the store. No policy is involved. |

Excluding the record does not affect resume: the copy retained in the compacted
transcript is what a resume reads (`core/prompts.py::build_resume_block`, deduplicated
by #52).

### Workflow inspection — the binding does not exist

To decide whether maintainer-managed guidance could be activated, one existing AgentGate
workflow that assigns work in a repository was inspected: the milestone handoff
(`agent-sessions/workflows/WF-*.handoff.json`).

| Question | Answer |
|---|---|
| Does the host supply a repository before the provider request? | **No.** A handoff carries `workflow_id`, `milestone_id`, `source_role`, `target_role`, `requested_action`, `base_commit`, `candidate_commit` — and no repository identity. |
| Does the host supply a task? | A label exists (`requested_action: review_milestone`), but it never reaches the runner. |
| Does any runner or bot read the workflow scope? | **No.** No code in `runners/` or `bots/` reads `workflow_id`, `target_role`, or `requested_action`. |
| Is this an inbound assignment? | **No.** `milestone_submit` is a *tool the agent calls*; it records an outbound request and "does not start an agent, approve anything, or advance the workflow". |
| Where do turns come from? | Every `run_prompt` call originates from a human message on Slack, Telegram or WhatsApp. |

**Conclusion: guidance stays deferred.** This workflow lacks a verified binding and the
runners have no inbound work-assignment path, so there is nowhere for the binding to
come from. The instruction half is moot until that changes.

### What activation would require

Not a better instruction, and not a taxonomy. Either:

1. a workflow that **dispatches** work to a runner, carrying the repository and task as
   host-supplied fields; or
2. a per-thread binding established from trusted state *within* the chat path — for
   example, an explicit operator command that binds a thread to a repository, recorded
   in the session store and re-resolved each request.

Both are host changes outside this slice. The seam
(`DeepInfraRunner._verified_work_item_binding()`) already accepts either, and returns
`None` today.

### Resume evidence

No real resume was observed losing essential state: the audit (#53) found response
capture disabled in the audited deployment, and the retained-handoff path (#52) delivers
what the transcript holds exactly once. There is therefore no captured case to justify
revisiting the deferred bounded-handoff work (criterion 2) yet.

### Chosen next slice

**None from this milestone.** The remaining items each need something this repository
does not yet have — a dispatching workflow, a host-verified session identity, or traces
showing a resume that lost state. Picking one up without that evidence would be building
against a guess, which is the failure mode the last three slices were designed to avoid.
