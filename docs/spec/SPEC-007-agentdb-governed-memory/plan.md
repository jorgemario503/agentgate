# SPEC-007 · Milestone plan

**Original base:** `b59cb3f` · **Spec version:** 1.0 · [Current status](status.md)

M01 was accepted as a failure-extraction and asset-contract prototype. The 18-asset
reproduction target (AC-05) carries forward to M03 and M04. M02 delivers passive
capture from structured tool results.

| Milestone | Slice | Verifiable end state |
|---|---|---|
| M01 | Contracts, writer, and dry run | The prototype builds candidate knowledge assets from archive evidence and validates them in a temporary store. |
| M02 | Passive capture | DeepInfra, Fireworks, and Local observe structured tool outcomes and atomically persist a bounded turn record under `memory/experience/`. Capture uses no model calls or automatic promotion. |
| M03 | Subtraction | Replace prose-derived work metadata with confirmed file-tool results and share turn finalization across open-model runners. Broader changes to existing AgentDB retrieval and lifecycle policies are deferred pending a demonstrated need. |
| M04 | Discovery and overhead | The first pilot compares DeepInfra's `failure_index` before restart, after restart, and with offline replay of the saved evidence. Repository- and task-scoped discovery still needs a trusted work item and a consumer. Measure runtime overhead before a rollout. |

## Dependency order

```
M01 ──► M02 ──► M03 ──► M04
```

M03 uses the structured producer delivered in M02. The broader default-path
and discovery criteria are tracked in the [handoff](HANDOFF.md).

## M04 offline pilot

The test drives a DeepInfra runner through four scripted Read calls, closes it,
reopens the AgentDB store and conversation, and queries the same `failure_index`
handler. The replay arm verifies the evidence file digest and checks that each
saved call and result matches a unique occurrence in the retained transcript.
It then reconstructs the execution log for the existing classifier.

| Fixture outcome | Restarted runner | Offline replay |
|---|---|---|
| Successful call quotes `error:` | Reported as a failure | Omitted from the failure index |
| Failed call has no error marker | Missed | Reported as unresolved |
| Failed call followed by a successful identical retry | Resolved | Resolved |

Offline replay matched the live index before restart. Run it with:

```bash
python -m pytest -q tests/test_memory_end_to_end.py::test_failure_index_restart_pilot_replays_saved_evidence
```

This measures classification on a controlled fixture. It leaves runtime behavior
and the bundled bot policy intact. The temporary AgentDB policy grants the
fixture identity read access to experience records. Production integration needs
a trusted logical-session binding and authorized reads. A thread address can be
reused, so matching transcript text or tool IDs alone cannot establish that
binding. The pilot leaves task improvement, archive growth in production, lookup
overhead, and scoped discovery unmeasured. AC-05 and AC-07 stay open.

## Validation dataset

- **Evidence:** 35 execution archives (`agent-sessions/*/*history*/*.json`), 2 399 `_artifacts`.
- **Historical priority:** E3/E4 cohort (runtime assessment §11.5), 6 sessions from 2026-11-29 through 2026-12-06.
- **Golden assets:** the 18 reconstructed assets (runtime assessment §13.3), used for AC-05.
- **Never**: the live store at `agentdb-workspace/database/agentdb.sqlite` (read-only copies only).
