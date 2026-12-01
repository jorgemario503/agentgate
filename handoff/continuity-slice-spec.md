# Session continuity slice — one handoff, only when needed

**Status:** proposed. Specifies the carried-forward session-continuity work.
**Base:** AgentGate `main` after #49. Agentdatabase 0.10.0.
**Predecessor:** compaction persistence (#51) — without it there is no summary to hand over.

## Goal

At a resume point, give the model **one** bounded handoff when essential session state
is missing, and none when the retained transcript already carries it — while reducing
the repeated prompt text a resume currently re-sends.

## What happens today (measured, not assumed)

`build_resume_block()` describes the session and replays the **last two turns**
(`RESUME_TAIL_TURNS = 2`, `RESUME_MAX_CHARS = 4000`). Three representative fixtures:

| Scenario | Resume block | Repeats existing handoff | Turns replayed |
|---|---|---|---|
| In-progress turn, sufficient history | 618 chars | no | 2 |
| **Resume that already has a handoff** (compacted transcript) | **747 chars** | **yes** | 3 |
| Resume with essential state missing | 613 chars | no | 0 |

Two defects follow.

**1. The handoff can be duplicated.** A compacted transcript begins with a
`[Summary of N earlier turn(s)…]` turn. Resume replays the last two turns *and* the
digest, so a summary written at compaction is delivered again — the same objective,
decisions and next step, twice. This is the "duplicate handoff" the acceptance
criteria name, and it exists today.

**2. A resume with nothing retained still spends 613 characters** describing a
history file that contains no usable state, instead of supplying the one thing that
would help.

## Design

**Detect equivalent state before adding anything.** A resume block is *equal* to
retained state when the transcript already contains a handoff that covers the same
session — recognised by the compaction summary turn, and by the resume block being
for the same logical session.

**One logical session, never a similarity match.** Two different questions, two
different rules:

* **Already in the transcript** — recognise it *there*. If the current transcript
  carries a handoff (the compaction summary turn), no second one is added. This is a
  structural check on the message list, not a comparison of wording.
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

| # | Case | Expectation |
|---|---|---|
| 1 | Resume whose transcript already carries an equivalent handoff | **zero** duplicate handoffs |
| 2 | Resume missing essential state | **one** bounded handoff covering objective, decisions, blockers, next step |
| 3 | Resume where the only matching summary belongs to a **different logical session** (similar wording, and a reused thread ID) | **zero** recovery — no cross-session handoff |
| 4 | In-progress turn with sufficient history | no handoff added; resume text no larger than today |

Measured per case: repeated context tokens, and whether objective / decisions /
blockers / next step survive.

## Order

1. **Compaction persistence** (#51) — without a persisted summary there is nothing to
   deduplicate against. Verify through actual compaction that the compacted transcript
   keeps its summary and AgentDB persists it.
2. **Dedupe and bounded handoff** — criteria 1–3.
3. **Replay reduction** — criterion 4, measured against today's numbers above.

## Open questions

- **What is the trusted logical-session identity?** The compaction summary turn is
  *content*, and content cannot distinguish two sessions that read alike. An explicit
  identity written alongside the persisted summary is what criterion 3 needs; where
  that identity comes from is the open question, because the thread id is an address,
  not a session.
- **`recall_session` remains unjustified.** It is specified only if the fixtures show
  older detail is still needed after a bounded handoff — no evidence of that yet.
