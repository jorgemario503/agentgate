# Standalone prompt — M02 operational assessment (post-deployment)

Copy everything below the line into a fresh session. It assumes SPEC-007 M02 is **deployed and
has seen real traffic**; it is not a code-review prompt.

---

## Context

DeepInfra, Fireworks, and Local write one bounded record per captured turn under
`memory/experience/<session-slug>/turn-<turn-id>` after its tool evidence is durable. M02 merged at
AgentGate `05ad0d2` and was validated against AgentDB 0.11.0. Confirm that the deployed runtime
includes the experience recall exclusion and its AgentDB policy grants experience writes.

Read first, in this order:
1. `docs/spec/SPEC-007-agentdb-governed-memory/HANDOFF.md`
2. `docs/spec/SPEC-007-agentdb-governed-memory/spec.md` — §B5 capture contract and §B6 acceptance criteria
3. `docs/spec/SPEC-007-agentdb-governed-memory/milestones/M02-passive-observation/attempts/attempt-001/operations.md`
4. `docs/spec/SPEC-007-agentdb-governed-memory/milestones/M02-passive-observation/attempt-001-consolidated.md`
   — the consolidated M02 record, for what was already measured offline (this file exists)

## What to assess

The automated validation is done. What is unknown is whether the feature **behaves in production**
and whether it is worth its cost. Answer these from real data:

1. **Is it writing?** For each runner that has run since deployment: how many turn records exist,
   per session and per turn, and how many turns produced none. Distinguish "no tool calls" from
   "capture failed".
2. **Is exactly one record live per turn?** Find any `(agent_id, key)` with more than one live record. If any
   exist, determine whether a writer, a restart, or a concurrent path produced them — this is the
   one property that must hold absolutely.
3. **What is the real growth rate?** Measure actual SQLite file growth and logical row bytes since
   deployment. Compare to the offline figures (~584 B logical / ~1 085 B file per archived
   version). Do they hold at production volume? Extrapolate to 30 and 180 days and say plainly
   when it becomes a problem.
4. **Is the evidence useful?** Sample current records. Does each `message_index` resolve to
   the matching `tool_call_id` in `archive_ref`, relative to the platform session base? Does
   the file contain the references omitted from the summary? Report older numeric-key records
   separately because their indexes still refer to the conversation history.
5. **Did anything regress?** Compare conflict-row counts, write audit volume and any AgentDB error
   output before and after deployment. The neutral path must create **no** conflicts.
6. **What does it cost?** Per-turn latency contribution if measurable; storage per 1 000 turns.
7. **Do captured records stay out of generic model recall?** Verify the deployed prefix
   exclusion on all runners. Distinguish model delivery from explicit, authorized inspection.
   The default bot policy grants writes and has no read grant for this namespace.

## Constraints

- **Read-only.** Use consistent SQLite snapshots made through a read-only source connection
  and open the snapshots in read-only mode. Keep all database inspection off the live workspace.
  Avoid `prepare_turn`, `run_sweep`, and `consolidate` during the assessment.
- No inference, no deployment, no code changes, no configuration changes.
- Separate **measured** from **inferred** from **unavailable** in every finding.
- Do not propose M03/M04 work as if it were authorized; record recommendations only.

## Deliverable

`docs/spec/SPEC-007-agentdb-governed-memory/M02-operational-assessment.md` with: dataset coverage
(window, runners, session counts), findings per question above with evidence references,
a measurement table, anything that contradicts the offline figures, and a short
retain/simplify/remove recommendation for the turn-record feature. Flag explicitly if the data
volume is too small to conclude anything.

---

## Notes for whoever assigns this

- The most likely finding is that **very little has been written**, because the deployment is new.
  A short window with <50 turn records cannot support conclusions about growth or usefulness —
  the prompt asks the agent to say so rather than manufacture confidence.
- The second most likely finding is **duplicate live records**. If that appears, it is a real
  defect in the one invariant M02 exists to guarantee; stop the assessment and escalate.
