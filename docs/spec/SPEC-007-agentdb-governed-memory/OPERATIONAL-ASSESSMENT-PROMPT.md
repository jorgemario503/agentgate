# Standalone prompt — M02 operational assessment (post-deployment)

Copy everything below the line into a fresh session. It assumes SPEC-007 M02 is **deployed and
has seen real traffic**; it is not a code-review prompt.

---

## Context

AgentGate runs agents (DeepInfra, Fireworks, Local) that now write **one bounded turn record per
turn** under `memory/experience/<session>/turn-NNNN` in AgentDB. The feature is SPEC-007 M02,
merged at AgentGate `05ad0d2`, writing through `agentdatabase==0.11.0` via
`db.assets.put(..., replace=True)`.

Read first, in this order:
1. `docs/spec/SPEC-007-agentdb-governed-memory/HANDOFF.md`
2. `docs/spec/SPEC-007-agentdb-governed-memory/spec.md` — §4 contracts, §B6 acceptance criteria
3. `docs/spec/SPEC-007-agentdb-governed-memory/milestones/M02-passive-observation/attempts/attempt-001/operations.md`
4. `docs/spec/SPEC-007-agentdb-governed-memory/milestones/M02-passive-observation/attempt-001-consolidated.md`
   — the consolidated M02 record, for what was already measured offline (this file exists)

## What to assess

The automated validation is done. What is unknown is whether the feature **behaves in production**
and whether it is worth its cost. Answer these from real data:

1. **Is it writing?** For each runner that has run since deployment: how many turn records exist,
   per session and per turn, and how many turns produced none. Distinguish "no tool calls" from
   "capture failed".
2. **Is exactly one record live per turn?** Find any key with more than one live record. If any
   exist, determine whether a writer, a restart, or a concurrent path produced them — this is the
   one property that must hold absolutely.
3. **What is the real growth rate?** Measure actual SQLite file growth and logical row bytes since
   deployment. Compare to the offline figures (~584 B logical / ~1 085 B file per archived
   version). Do they hold at production volume? Extrapolate to 30 and 180 days and say plainly
   when it becomes a problem.
4. **Is the evidence useful?** Take a sample of turn records and check: does
   `(session_id, message_index, tool_call_id)` actually resolve in the retained history? What
   fraction of `evidence_omitted` is being triggered, and does the archive still hold the rest?
5. **Did anything regress?** Compare conflict-row counts, write audit volume and any AgentDB error
   output before and after deployment. The neutral path must create **no** conflicts.
6. **What does it cost?** Per-turn latency contribution if measurable; storage per 1 000 turns.
7. **Is any of it read?** Nothing consumes these records until M04. Confirm that is still true and
   that no recall/injection path has been touched.

## Constraints

- **Read-only.** Use isolated copies of any database (`cp` then `sqlite3 'file:…?mode=ro'`). Do not
  run `prepare_turn`, `run_sweep`, `consolidate`, or any write.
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
