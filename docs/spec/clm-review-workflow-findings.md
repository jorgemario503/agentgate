# CLM M1 — review workflow independence assessment

**Scope:** read-only investigation, as instructed. No handoff-framework changes made.

## What was supposed to happen

The `product-spec-driven` procedure requires that, after a handoff is approved,
the trusted coordinator launches a **separate** reviewer session with its own
context, and that the reviewer be independent of the implementer.

## What actually happened

| Step | Expected | Observed |
|---|---|---|
| 1. Implementer submits handoff | `HO-…handoff.json` written with `authorization_status: pending_human_approval` | Yes — `CLM:M1:001:implementer_to_reviewer.handoff.json` |
| 2. Human approves | Gate decision recorded; handoff transitions to authorized | Gate file written and schema-valid: `decision_status: recorded`, `outcome: APPROVED`, `next_action: authorize_reviewer` |
| 3. Handoff record updated | `authorization_status` becomes `approved` | **No.** The handoff record still reads `pending_human_approval` |
| 4. Coordinator launches reviewer | A new session, separate identity | **No such component exists** |
| 5. Reviewer reviews | Independent inspection | Not performed by any separate agent |

## Root cause

`core/handoff/submit.py` is explicitly *request-only*. Its module docstring states it
"never spawns, approves, or transitions" and that "the coordinator (a later
milestone, separate process) reads the record". **That coordinator does not exist
in this repository.** Verified by search: nothing outside `submit.py` and
`validate.py` reads `authorization_status`, and there is no process that consumes
`*.gate.json` to launch anything.

So the workflow terminates at step 2. The gate decision is recorded correctly, but
nothing acts on it. Every review in this milestone — including the one labeled
"independent review report" — was performed by the implementing agent in the same
session, because no mechanism exists to create a reviewer that is not the
implementer.

## Consequence for this milestone

The review deliverable `clm-m1-independent-review.md` is **not independent**. It
says so in its own §1, and that self-assessment was correct. It is a second-pass
self-review with an adversarial brief. It did find defects the implementer missed
(two P1s and a P0), which is evidence that a second pass has value — but value is
not independence, and it must not be counted as such.

## Defects, for separate tracking

**WF-1 · Gate decisions are recorded but never consumed.** `HO-*.gate.json` has no
consumer. Approving a handoff changes nothing operationally. Severity: high — it
makes the human approval gate advisory rather than effective.

**WF-2 · The handoff record is not updated on approval.** `authorization_status`
stays `pending_human_approval` after an `APPROVED` gate decision, so the two
records contradict each other. Any future coordinator reading the handoff first
would see it as unauthorised.

**WF-3 · No reviewer instantiation path exists.** There is no coordinator, so
"independent review" cannot be achieved by this framework as shipped. Everything
labelled independent is, in fact, same-agent.

**WF-4 · No identity separation enforcement.** Even with a coordinator, nothing
records reviewer identity or rejects a review submitted by the implementer.

## Recommendation

1. Treat WF-1 and WF-3 as blockers for the *process*, not for M1's code. M1's code
   is unaffected.
2. Until a coordinator exists, do not label any review "independent". Record
   reviews as "self-review, N passes" and require a human to weigh them.
3. Implement the coordinator (M1.1 or a dedicated workflow milestone): consume
   `gate.json`, update `handoff.json`, spawn a reviewer with a fresh session and a
   recorded identity, and reject a review whose author matches the implementer.

## What this report does not do

It does not modify the handoff framework, and it does not claim the current
candidate has been independently reviewed. It has not.
