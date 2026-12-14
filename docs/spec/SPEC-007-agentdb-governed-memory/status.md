# SPEC-007 · Status

**Spec version:** 1.0 · **Approved decisions:** Q-01…Q-11 · **Upstream:** agentdatabase 0.11.0 (PyPI)

> **New agent: read `HANDOFF.md` first.**

## What to review

Use this map to identify the owning workstream. For each change, report the
milestone or phase, what the evidence verifies, and the next open acceptance
check. An archive or replay can support more than one workstream, with a
separate verdict for each.

| Workstream | Review question | Verified and pending |
|---|---|---|
| [SPEC-007 M01–M03 · Capture and work metadata](#milestones) | Did AgentGate record the actual tool outcome and use confirmed file operations for its work summary? | M01 validated the prototype. M02 capture was verified on one Slack/DeepInfra session. M03 shipped the metadata cleanup and still needs a live rollout check. |
| [SPEC-007 M04 · Discovery and restart continuity](plan.md#m04-remaining-work-and-harness-dependencies) | After restart, does an authorized lookup use the right saved receipt? Does knowledge discovery stay within the verified repository and task? | The [bound runner fixture](plan.md#m04-offline-pilot) verifies lookup and fallback for one saved turn. Next, evaluate the runner lookup on representative histories. |
| [Harness Phase 1 · Reliability](../../open-model-harness-reliability-and-optimization.md#deepinfra-request-baseline) | Can we trace a blocked completion from the outbound request and sent tool results through the guard, retry, usage, and delivery? | DeepInfra tracing, Slack delivery correlation, and runner-issued request metering have offline coverage. The next natural tag incident is the live check. |
| [Harness Phases 2 and 5 · Hooks and provider routing](../../open-model-harness-reliability-and-optimization.md#hooks-and-routing-reconciliation) | Can lifecycle extensions run within their authority, and where may an inference request go? | The contracts and ownership are mapped. A shared hook registry and dynamic provider routing remain proposed. |
| [Harness Phases 3–6 · Execution optimization](../../open-model-harness-reliability-and-optimization.md#phased-backlog-and-acceptance) | Can the runner skip an inference while preserving correctness, authorization, and tool behavior? | The HarnessMinusMinus source assessment is complete. Observe-mode equivalence, the guarded proof of concept, and actual inference savings remain to be demonstrated. |

SPEC-007 operation routing determines what evidence to record. Provider
routing chooses an eligible place to run inference. The execution controller
decides whether another inference is needed. AgentOrchestrator owns workflow
state. M04 can proceed while the harness waits for a natural tag incident.

## Milestones

| ID | State | Candidate |
|---|---|---|
| M01 contracts + writer + dry-run | **ACCEPTED as failure-extraction / asset-contract prototype** | `ef3270d` (code `84731dd`) |
| M02 passive structured observation | **Merged.** First live Slack/DeepInfra sample verified capture and evidence integrity. The summary budget fix merged in PR #75 (`e36d117`). | [M02 operational assessment](M02-operational-assessment.md) |
| M03 | Structured work metadata and shared finalization merged in PR #74 (`7ef6341`). | Rollout unverified |
| M04 | DeepInfra restart and scoped discovery pilots verified locally. A preliminary replay compared 651 matched outcomes. | runner-path lookup with trusted bindings, end-to-end latency, relation traversal and rollout open |

## Release readiness (closed)

| Item | Result |
|---|---|
| Session-close lifecycle and buffer cleanup | **2 defects found and fixed** — a leaked buffer, and a flush ordered after the client was dropped (which the durability guard correctly refused). Unfinalized turns now persist as `interrupted`. |
| Environment metadata | Explicit caller label → `AGENTGATE_ENV` → `local`. The runners use the environment setting or default. |
| Logical key vs historical record | Documented: the **key** is durable identity, the **id** is per-version. Relations reference keys, so they resolve across versions. Consumers must persist keys, never record ids. |
| Retained bytes vs SQLite growth | The temporary-store benchmark measured **584 B** logical and **1,085 B** file growth per archived version (**1.86×**). The difference came from 4 KB-page fill and index pages. The capture writer has no pruning policy. |

## Upstream (agentdatabase 0.11.0)

- Published on [PyPI](https://pypi.org/project/agentdatabase/0.11.0/) from AgentDB PR #26, commit `c4e4a6b`, tag `v0.11.0`. The published wheel SHA-256 is `926675e9ef7819b7299cac51543557a467830a4a94e18e025d1e43914fe9d84f`.
- MCP 2.x compatibility fixed (`FastMCP` → `MCPServer` fallback); 12 MCP tests pass on `mcp` 2.3.0
  and the module still imports on 1.30.0.
- AgentGate dependency raised to `agentdatabase>=0.11.0`.

## Carried forward

| Item | Owner |
|---|---|
| **AC-05** — 3 reproducible / 10 deferred / 5 out-of-scope | Track the three-way fixture report in M04. The historical 14/18 exact-reproduction target remains unmet. |
| AC-03 broader default-path bypass | deferred pending a demonstrated need |
| AC-07 scoped discovery | Two-repository fixture passes on DeepInfra with a trusted host binding. Live rollout is open. |
| Claude runner coverage | deferred |
| Retention policy | **consumer-defined by design** |

## Operational follow-up

The default bot policy grants write access to `memory/experience/`. The runners
exclude the prefix from generic recall, including with a custom read grant.
The first live Slack/DeepInfra sample verified all nine tool turns and their
archives. An offline rebuild verified the revised summary sizes. Confirm the
running bot includes PR #75, then repeat the capture and archive checks on a
file-heavy turn. Live coverage on Fireworks and Local, storage growth, and
latency remain unmeasured.

The turn-history follow-up uses platform message identity and a separate tool evidence
archive. Scripted runner tests cover restart, redelivery, Local trimming, Fireworks
compaction, and session close. The existing temporary-store size measurements predate
the evidence archive.

The [M04 pilot](plan.md#m04-offline-pilot) reproduced and corrected one false
positive and one missed failure after restart. A subsequent offline replay of
five DeepInfra Slack sessions corrected 27 false positives and three missed
failures across 651 matched outcomes. The replay excluded 87 unmatched or
ambiguous entries and 14 without a usable execution verdict. It made no model
calls. Its timings exclude archive reads and matching. The live runner still
falls back to transcript text after restart. Runtime evidence recovery remains
gated on a trusted logical-session binding and authorized reads. The
[scoped knowledge pilot](plan.md#m04-scoped-knowledge-discovery-pilot) uses
authorized reads and passes with a scripted host. Production still needs a trusted
work-item binding and evaluation with representative tasks.

The [Slack replay closeout](plan.md#slack-replay-closeout) records the completed
offline comparison and output-limit replay. Live Slack replies exhausted both
the 4,096- and 8,192-token caps. The three-bullet checkpoint succeeded in the
same thread, and the subsequent implementation turn again exhausted 8,192
tokens before any tool call was saved. The runner now sends a cap only when
one is configured. With the AgentGate cap cleared, the implementation turn
completed in the same thread with 22 successful tool calls and a verified
evidence archive. Automatic cutoff recovery remains open. The hand-seeded
review verified scoped delivery. The read-only `failure_index` runner fixture now
verifies fallback and measures total lookup time for one turn. The next M04 check
evaluates that lookup on representative histories.
The [remaining M04 work](plan.md#m04-remaining-work-and-harness-dependencies)
defines the binding and rollout checks that follow.

Open-model runners now report successful file operations to the existing AgentDB work
log and directory tracker. Session summaries and turn outcomes keep their existing
lifecycle. Capture records a repository when its configured workspace is a Git root.
Scratch paths inside another checkout leave the repository unknown.
For the M03 rollout check, close the sampled session and compare its generated
work summary and directory entries with the confirmed file operations in the
same session's evidence archive.
