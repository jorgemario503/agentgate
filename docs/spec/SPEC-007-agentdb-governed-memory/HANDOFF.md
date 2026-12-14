# SPEC-007 — handoff to a new agent

**Updated:** 2026-12-10 · **Spec version:** 1.0 · **State:** M01 prototype accepted, M02 first live capture verified, M03 cleanup merged with rollout unverified, M04 open
**Entry point for a fresh agent:** `docs/spec/SPEC-007-agentdb-governed-memory/spec.md`

For a quick review, start with [What to review](status.md#what-to-review).
It maps each SPEC-007 milestone and harness workstream to its acceptance check.

> **Read in this order:** this file → `status.md` → `spec.md` (contracts and amendments) →
> `plan.md` → the milestone reports you need. Do not read the M02 attempt directory end to end;
> §4 below says which files still carry unique evidence.

---

## 1. Where the work stands

| Milestone | State | Evidence |
|---|---|---|
| **M01** contracts + writer + dry-run | **ACCEPTED as a prototype only** — not as the memory model | `milestones/M01-contracts-and-writer/attempts/attempt-001/implementation-report.md` |
| **M02** passive structured observation | **Merged.** Capture verified in one live Slack/DeepInfra session. | [Operational assessment](M02-operational-assessment.md) |
| **M03** subtraction | **Cleanup merged.** Live rollout validation pending. | [Plan](plan.md) and [status](status.md) |
| **M04** discovery + overhead | **DeepInfra pilots verified locally** | [Restart replay](plan.md#m04-offline-pilot) and [scoped knowledge discovery](plan.md#m04-scoped-knowledge-discovery-pilot). Live binding and evaluation remain open. |

**Upstream:** `agentdatabase==0.11.0` published to PyPI from agentdb commit `c4e4a6b` / tag
`v0.11.0` (PR #26). MCP metadata issue tracked for **0.11.1**.

## 2. Pending operational validation (the human owns this)

The first live sample verified one experience record for each of nine tool
turns and complete evidence in their archives. Tests verified restart and
redelivery with an isolated AgentDB store. The next operational checks are:

1. Confirm the running bot includes PR #75 and the current recall exclusion and
   write policy. Check that a file-heavy turn produces one live record, stays
   within the 1 KiB target, and has resolvable evidence.
2. Close that session and check the M03 work summary and directory tracker
   against confirmed file operations in the archive.
3. Measure storage growth and latency over more traffic and sample the other
   open-model runners used in the deployment. Claude coverage is deferred.

The bundled policy grants experience writes. Custom scopes must grant
`memory/experience/` explicitly to enable capture. Every runner excludes the namespace
from generic model recall, including when an operator configures read access.

## 3. Decisions in force

All of Q-01…Q-11 are resolved and recorded in `spec.md` (see the `## A1`–`## A4` amendments and
their tables). The ones a new agent is most likely to violate:

| Decision | In force |
|---|---|
| **Q-07** | No automatic knowledge promotion. Recurrence is metadata, never a write trigger. There must be **no** recurrence threshold constant anywhere. |
| **Q-08** | ≤8 evidence refs + `occurrence_count` + `evidence_omitted`; no per-occurrence `relate()` calls. |
| **Q-09** | Atomic replacement is AgentDB's job. Do not reintroduce a host-side retirement workaround. |
| **DEC-905** | Observation comes from `ToolResult`, **never** from parsing assistant prose. |
| **DEC-907** | Do not revive compaction summaries or checkpoint bookkeeping to produce memories. |

## 4. Outstanding acceptance criteria

| ID | State |
|---|---|
| **AC-05** | **OPEN, carried to M03–M04.** Baseline 3 reproducible / 10 deferred / 5 out-of-scope of the 18 reconstructed assets. Any future claim of fixture coverage must quote all three numbers. Exact reproduction target (≥14/18) remains **unmet**. |
| AC-03 | broader default-path bypass is deferred until there is evidence it helps an existing consumer. |
| AC-07 | The DeepInfra discovery fixture passes across two repositories and multiple tasks with a trusted host binding. |
| AC-08 | Structured work metadata replaces the prose producers on main. Scripted tests verify session summaries, outcomes, and conflicts. Live rollout validation is pending. |
| AC-01, AC-02, AC-04, AC-06, AC-09…AC-14 | covered by the M01/M02 validation. See `spec.md` §B6 and the consolidated report. |

## 5. Subtraction already delivered

M02 removed `_retire_previous` in subtraction S3. M03 replaces the assistant-reply
scans used for work context and directories. It also removes the per-runner
experience persistence wrappers (S5). Existing AgentDB retrieval and lifecycle
policies remain in effect.

## 6. Report consolidation — done

The nine incrementally-written M02 reports were consolidated into
`milestones/M02-passive-observation/attempt-001-consolidated.md`, and the originals were retired.
**Git history retains them verbatim** for anyone who needs the original wording.

Retired: `implementation-report`, `integration-gaps-report`, `release-readiness`,
`consolidation-report`, `final-report`, `loc-breakdown`, `upstream-precondition-check`,
`upstream-candidate-verification`, `pr-description`.

Kept separate: `operations.md` — an operator procedure, not a report.

Every measured figure from the originals is preserved in the consolidated record: the test-count
progression (1597→1706), per-turn overhead (p50 1.210 ms), storage (584 B logical / 1 085 B file
per archived version, 1.86×), the 13-vs-25 production LOC split, and the seven known limitations.

## 7. Handoff files

The handoff, activation procedure, and earlier scoped-knowledge design are tracked and
available in a fresh clone.

## 8. Dependency — resolved: range in `requirements.txt`, no constraints file

**Decision (applied):** `requirements.txt` keeps `agentdatabase>=0.11.0`, matching the
repository's convention (13 range constraints, 0 pins). The separate `constraints-agentdb.txt`
was **removed** — it added a second install path for no gain, and CI never consumed it.

**0.11.0 is the validated version**, documented in `requirements.txt` and in `operations.md`.
The gate that actually matters is the **runtime contract check**, which stays:

```python
inspect.signature(AgentDB.write).parameters  # must contain 'replace'
```

If the check fails, the writer refuses rather than appending duplicates: memory capture is off,
the agent runs normally, and the reason is reported. So an operator who installs a *newer* 0.11.x
is safe (`replace=` is present), and one who somehow installs an older package loses capture
without losing the agent.

CI installs from the range and checks the installed package for atomic replacement, exact
recall exclusions, and managed-guidance lookup before running tests.

## 9. What a new agent must not do without new authorization

Begin M03 or M04 · deploy · publish a release · paid inference · change `permissions.yaml` or
`memory.yaml` · close or retire SPEC-007 · add automatic promotion, decay, deduplication or
consolidation (DEC-903/Q-07).
