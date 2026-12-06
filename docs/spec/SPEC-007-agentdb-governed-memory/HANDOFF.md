# SPEC-007 — handoff to a new agent

**Written:** 2026-12-07 · **Spec version:** 1.0 · **State:** M01 and M02 merged; M03/M04 not started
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
| **M03** subtraction | **NOT STARTED** | scope in `spec.md` §7 / §A9, `plan.md` |
| **M04** discovery + overhead | **NOT STARTED** | scope in `spec.md` §7 / §A9 |

**Upstream:** `agentdatabase==0.11.0` published to PyPI from agentdb commit `c4e4a6b` / tag
`v0.11.0` (PR #26). MCP metadata issue tracked for **0.11.1**.

## 2. Pending operational validation (the human owns this)

M02 is merged and its **automated** validation is complete (`1706 passed, 6 skipped` at the
merged tree; the published package was verified from PyPI by artifact hash). What is **not** done:

1. **Deployment has not happened.** The bot has not been restarted onto the merged code.
2. **No production turn has written a real turn record.** Every write so far was to a temporary
   store. The first live check is: after a real turn, `memory/experience/<session>/turn-NNNN`
   exists, exactly one live record per turn, `conflicts` count unchanged.
3. **Retention is unexercised in production.** Superseded rows accumulate (~584 B logical /
   ~1 085 B file per archived version) and nothing prunes them. That is by design, but nobody has
   watched it grow yet.
4. **Claude runner is uncovered** — no structured `ToolResult` boundary; deferred.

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
| AC-01…AC-04, AC-06…AC-14 | satisfied; see `spec.md` §B6 and the M02 final report for the mapping |

## 5. Known staleness in the spec (fix opportunistically, do not act on it)

- `spec.md:393` says M03 "removes `_retire_previous`". **That already happened** in subtraction S3;
  the function no longer exists. M03's remaining scope is prose-producer removal and bypassing
  scoring/decay/conflict/consolidation on the default path.
- `status.md` records M02 as "ACCEPTED for final review" at `185d283`. It is now merged at
  `05ad0d2`. Treat this file as the authoritative status until `status.md` is corrected.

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

## 7. Accessibility defect — must be fixed before handoff

`docs/spec` is **gitignored** (`.gitignore:12`), so spec files exist in the repo only because they
were force-added individually. Two consequences found by inspecting what a fresh clone actually
contains:

| File | Status |
|---|---|
| `milestones/.../M02-passive-observation/attempts/attempt-001/operations.md` | **UNTRACKED** — a fresh agent gets no activation or rollback procedure |
| `docs/spec/agentdb-scoped-learned-knowledge.md` | **UNTRACKED** — and `spec.md` links to it in two places, so those links dangle |

**Fix (not applied here, per "do not modify"):**

```
git add -f docs/spec/SPEC-007-agentdb-governed-memory/milestones/M02-passive-observation/attempts/attempt-001/operations.md
git add -f docs/spec/agentdb-scoped-learned-knowledge.md
git add -f docs/spec/SPEC-007-agentdb-governed-memory/HANDOFF.md
```

Until that is done, "the workspace is accessible to a fresh agent" is **not** true.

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

**Caveat retained:** CI installs from the range and does not assert the resolved version. If a
future 0.12.x changes the contract, CI would not catch it before a runner did. The mitigation is
the runtime check above, and — if that is judged insufficient — a CI assertion rather than a
pinned dependency.

## 9. What a new agent must not do without new authorization

Begin M03 or M04 · deploy · publish a release · paid inference · change `permissions.yaml` or
`memory.yaml` · close or retire SPEC-007 · add automatic promotion, decay, deduplication or
consolidation (DEC-903/Q-07).
