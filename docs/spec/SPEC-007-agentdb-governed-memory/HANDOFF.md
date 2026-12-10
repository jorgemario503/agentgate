# SPEC-007 — handoff to a new agent

**Written:** 2026-12-07 · **Spec version:** 1.0 · **State:** M01 prototype accepted, M02 merged, M03 cleanup implemented locally, M04 open
**Entry point for a fresh agent:** `docs/spec/SPEC-007-agentdb-governed-memory/spec.md`

> **Read in this order:** this file → `status.md` → `spec.md` (contracts and amendments) →
> `plan.md` → the milestone reports you need. Do not read the M02 attempt directory end to end;
> §4 below says which files still carry unique evidence.

---

## 1. Where the work stands

| Milestone | State | Evidence |
|---|---|---|
| **M01** contracts + writer + dry-run | **ACCEPTED as a prototype only** — not as the memory model | `milestones/M01-contracts-and-writer/attempts/attempt-001/implementation-report.md` |
| **M02** passive structured observation | **MERGED** — AgentGate PR #66, merge SHA `05ad0d2` | `milestones/M02-passive-observation/attempt-001-consolidated.md` |
| **M03** subtraction | **Cleanup implemented locally** | [plan](plan.md) and [status](status.md) |
| **M04** discovery + overhead | **Offline pilot verified** | [DeepInfra restart replay](plan.md#m04-offline-pilot). Live scoped discovery and evaluation remain open. |

**Upstream:** `agentdatabase==0.11.0` published to PyPI from agentdb commit `c4e4a6b` / tag
`v0.11.0` (PR #26). MCP metadata issue tracked for **0.11.1**.

## 2. Pending operational validation (the human owns this)

M02 is merged and its **automated** validation is complete (`1706 passed, 6 skipped` at the
merged tree; the published package was verified from PyPI by artifact hash). What is **not** done:

1. **Deployment is unverified.** Confirm the running bot includes the current permissions and
   recall exclusion.
2. **First-turn persistence is unverified in production.** After a real tool turn, look for
   `memory/experience/<session-slug>/turn-<turn-id>`, one live record for that key and agent,
   and an unchanged conflict count. Resolve a sampled reference through the record's `archive_ref`.
3. **Production retention is unverified.** The temporary-store measurements were about
   584 B logical and 1,085 B file growth per archived version. The capture writer provides
   no pruning policy.
4. **Claude runner is uncovered** — no structured `ToolResult` boundary; deferred.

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
| AC-07 | scoped discovery belongs to M04. The offline replay verified one same-session fixture with an explicit read grant. |
| AC-08 | structured work metadata replaces the prose producers locally. Scripted tests verify session summaries, outcomes, and conflicts. |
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
