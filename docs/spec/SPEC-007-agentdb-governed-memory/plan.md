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
| M04 | Discovery and overhead | DeepInfra has an offline `failure_index` restart replay and a scripted repository- and task-scoped discovery pilot. Production integration needs a trusted work item and representative evaluation. Measure runtime overhead before rollout. |

## Dependency order

```
M01 ──► M02 ──► M03 ──► M04
```

M03 uses the structured producer delivered in M02. The broader default-path
and discovery criteria are tracked in the [handoff](HANDOFF.md).

## M04 offline pilot

The test drives a DeepInfra runner through four scripted Read calls, closes it,
reopens the AgentDB store and conversation, and queries the same `failure_index`
handler. With an attested turn ID and exact archive reference supplied by the
fixture host, the runner reads the AgentDB asset as its own agent identity,
verifies the archive digest, and matches saved calls and results to unique
transcript occurrences. The existing classifier consumes those receipts. The
test also runs the original offline replay as an independent comparison.

| Fixture outcome | Restarted runner without a binding | Bound runner and offline replay |
|---|---|---|
| Successful call quotes `error:` | Reported as a failure | Omitted from the failure index |
| Failed call has no error marker | Missed | Reported as unresolved |
| Failed call followed by a successful identical retry | Resolved | Resolved |

Offline replay matched the live index before restart. Run it with:

```bash
python -m pytest -q tests/test_memory_end_to_end.py::test_failure_index_restart_pilot_replays_saved_evidence
```

The test verifies fallback for a denied reader, wrong turn, missing or altered
archive, and ambiguous transcript occurrences. A local run measured about
0.04 ms for transcript classification and 0.98 ms for the bound lookup, including
AgentDB access, file reads, digest verification, and matching. These are one
small fixture's timings. The standard bot still has no binding and uses
transcript fallback. Production integration needs a trusted logical-session
binding and authorized reads. A thread address can be
reused, so matching transcript text or tool IDs alone cannot establish that
binding. The pilot leaves task improvement, archive growth and representative
lookup overhead in production, and scoped knowledge discovery unmeasured.

## M04 scoped knowledge discovery pilot

DeepInfra uses the host's verified repository and task for the current turn. It
queries AgentDB with the platform agent's own identity and places up to five
matching trigger/action pairs in the existing per-turn memory block. AgentDB 0.11.0
lists only records authored by and readable to that identity. The generic
recall exclusion applies to `memory/knowledge/` on all runners.

The scripted runner test uses two repositories and changes the task within one
thread. It verifies the provider request for each turn, including one with no
binding and records that are unreadable or withdrawn.

```bash
python -m pytest -q tests/test_memory_end_to_end.py::test_deepinfra_discovers_only_authorized_knowledge_for_the_current_work_item
```

A warm lookup microbenchmark on AgentDB 0.11.0 used eight matching assets and
100 repetitions per trial. At 8 total rows, lookup took 0.016 ms p50 and
0.017 ms p95. At 1,008 total rows, it took 0.069 ms p50 and 0.074 ms p95.
These figures cover the synchronous lookup in an isolated store. They exclude
runner scheduling and provider latency. AgentDB's `find()` scans stored records,
so the five-result cap bounds prompt size and production scale still needs
measurement.

The standard bot has no trusted work-item binding. Live evaluation, relation
traversal, and structured `failure_index` recovery after restart remain open.

## Slack replay closeout

Two saved DeepInfra sessions were replayed with scripted provider responses
and temporary stores.

| Replay | Result |
|---|---|
| Spec implementation review | The review request used the transcript up to the review checkpoint. The scoped arm received one reminder backed by an earlier successful `unittest` invocation. The baseline received zero. |
| Output-limit incident | The initial turn and two plain retries received scripted `length` responses. All 11 completed tool results remained in history once each. A later scripted short reply passed the reply check. |

The replay verifies prompt assembly and preservation of completed work.
After the bot restart, Slack reported DeepInfra output cutoffs at **4,096**
and **8,192** completion tokens. Each matched the cap AgentGate sent. A
three-bullet checkpoint later completed without tools in the same thread.
The subsequent implementation request hit the 8,192-token cap before any
tool call was saved. The archive cannot distinguish tokens spent on reasoning
from tokens spent drafting a tool call or reply.

The user removed the AgentGate output cap and retried the implementation in
the same Slack thread. The saved turn finished with a final reply and 22
tool calls, all recorded as successful. The evidence archive matched its
digest. This verifies that the task could complete with the provider's limit
and closes the live check for the cap change. Automatic recovery when a
provider cuts off generation remains unverified.

A separate read-only check traced the two original DSML tagged replies to
their immediately preceding tool results. An `Edit` reported success and a
Bash source inspection returned the requested text. The old transcripts lack
structured exit status, outbound tool-schema presence, and completion IDs.
Neither tagged reply carried a structured call. In a scan of 39 saved Slack
transcripts, 36 replies matched the current DSML detector. Of those, 35
immediately followed a tool result. Fourteen results reported a successful
edit or write, and the other 21 had no saved status or explicit failure marker.
These are retrospective matches. They establish the sequence of events and
leave the cause of the protocol leak open.

The hand-seeded review reminder demonstrated delivery of a scoped asset. Its
paired live review is deferred because it would measure the value of a
hand-written instruction. M04 proceeds without a maintainer-curated registry.

## M04 remaining work and harness dependencies

The [status page](status.md#operational-follow-up) records the preliminary
five-session replay. Keep the offline result separate from runner-path
validation and live rollout.

1. **Evaluate the runner lookup on representative histories.** Use authorized
   copies of saved sessions with automatically captured tool outcomes. Compare
   the restarted `failure_index` transcript fallback with an evidence-backed
   lookup. Report missed failures, false positives, successful retry resolution,
   and unknown outcomes. Exercise denied, missing, and ambiguous evidence.
   Measure end-to-end latency including archive reads and receipt matching.
   Archive durability under AC-13 supplies the evidence for this check.
2. **Verify both runtime bindings before rollout.** Evidence recovery requires
   an authorized read and a trusted logical-session identity. Knowledge
   discovery requires a trusted work-item repository and task, as exercised
   by the two-repository AC-07 fixture. A thread address or tool-call ID alone
   cannot attest a logical session. Treat pre-correlation records as
   missing source-request metadata when applicable, and keep the transcript
   fallback when structured evidence is unavailable or ambiguous. Measure
   lookup overhead before deciding on storage changes.
3. **Report fixture and relation coverage separately.** AC-05 tracks the
   18-fixture three-way classification, currently 3 reproducible, 10 deferred,
   and 5 out of scope. The historical 14/18 exact-reproduction target remains
   unmet. Scoped lookup does not establish recurrence discovery through
   relations. Relation traversal remains open, with recurrence used as
   evidence rather than an automatic promotion trigger under Q-07.

Reuse the existing turn archive and receipts across this work and the
[harness roadmap](../../open-model-harness-reliability-and-optimization.md#relationship-to-spec-007).
M04 can validate the read-only lookup ahead of live tag validation, broader
provider metering, or a router or controller. Harness Phase 3 can use the
same replay findings to identify which receipts support a later
decision. That phase has its own behavioral-equivalence and cost criteria.

## Validation dataset

- **Evidence:** 35 execution archives (`agent-sessions/*/*history*/*.json`), 2 399 `_artifacts`.
- **Historical priority:** E3/E4 cohort (runtime assessment §11.5), 6 sessions from 2026-11-29 through 2026-12-06.
- **Golden assets:** the 18 reconstructed assets (runtime assessment §13.3), used for AC-05.
- **Never**: the live store at `agentdb-workspace/database/agentdb.sqlite` (read-only copies only).
