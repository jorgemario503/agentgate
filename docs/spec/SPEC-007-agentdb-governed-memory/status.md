# SPEC-007 · Status

**Spec version:** 1.0 · **Approved decisions:** Q-01…Q-11 · **Upstream:** agentdatabase 0.11.0 (PyPI)

> **New agent: read `HANDOFF.md` first.**

## Milestones

| ID | State | Candidate |
|---|---|---|
| M01 contracts + writer + dry-run | **ACCEPTED as failure-extraction / asset-contract prototype** | `ef3270d` (code `84731dd`) |
| M02 passive structured observation | **Merged.** First live Slack/DeepInfra sample verified capture and evidence integrity. The summary budget fix merged in PR #75 (`e36d117`). | [M02 operational assessment](M02-operational-assessment.md) |
| M03 | Structured work metadata and shared finalization merged in PR #74 (`7ef6341`). | Rollout unverified |
| M04 | DeepInfra restart and scoped discovery pilots verified locally | representative replay, trusted runtime bindings, relation traversal and rollout open |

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
positive and one missed failure after restart. The live runner still falls back
to transcript text after restart. Runtime evidence recovery remains gated on a
trusted logical-session binding. The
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
review verified scoped delivery. The next M04 evaluation uses automatically
captured outcomes to assess `failure_index` after restart.
The [remaining M04 work](plan.md#m04-remaining-work-and-harness-dependencies)
separates that replay from production binding and the harness rollout.

Open-model runners now report successful file operations to the existing AgentDB work
log and directory tracker. Session summaries and turn outcomes keep their existing
lifecycle. Capture records a repository when its configured workspace is a Git root.
Scratch paths inside another checkout leave the repository unknown.
For the M03 rollout check, close the sampled session and compare its generated
work summary and directory entries with the confirmed file operations in the
same session's evidence archive.
