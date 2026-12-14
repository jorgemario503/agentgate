# Open specifications

This index lists open specifications. Earlier designs and milestone evidence remain in the
directory for reference. Current setup and runtime behavior live in `README.md`,
`ARCHITECTURE.md`, and the operator guides in `docs/`.

Use [What to review](SPEC-007-agentdb-governed-memory/status.md#what-to-review)
to find the milestone or harness phase that owns a change and its next acceptance check.

| Spec | Status | Entry point |
|---|---|---|
| SPEC-007 — AgentDB governed memory (parent assets, passive observation, discovery) | **M01 prototype accepted, M02 first live sample verified, M03 merged, M04 scoped discovery tested locally** | [`SPEC-007-agentdb-governed-memory/status.md`](SPEC-007-agentdb-governed-memory/status.md) |
| Open-model harness reliability and execution optimization | **DeepInfra reliability diagnostics tested locally. Controller proposed.** | [Assessment and phased backlog](../open-model-harness-reliability-and-optimization.md) |

## Evidence inputs (not specifications)

| Document | Role |
|---|---|
| [`agentdb-runtime-assessment.md`](agentdb-runtime-assessment.md) @ `b59cb3f` | the empirical foundation for SPEC-007 |
| [`agentdb-scoped-learned-knowledge.md`](agentdb-scoped-learned-knowledge.md) | earlier design input for the deferred tool-first pilot |

Also present (not yet indexed, pre-existing workspaces): `01-…`–`06-…` milestone
directories, `clm-*`, `context-lifecycle*`, `handoff-*`, `phase0-audit.md`,
`product-spec-driven.md`, `patch/`, `assessment/`, `archive/`, `clm-evidence/`.
They are not indexed here because this file is new; indexing them is a
follow-up, not a SPEC-007 obligation.
