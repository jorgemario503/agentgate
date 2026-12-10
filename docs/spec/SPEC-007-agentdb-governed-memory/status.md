# SPEC-007 · Status

**Spec version:** 1.0 · **Approved decisions:** Q-01…Q-11 · **Upstream:** agentdatabase 0.11.0 (PyPI)

> **New agent: read `HANDOFF.md` first.**

## Milestones

| ID | State | Candidate |
|---|---|---|
| M01 contracts + writer + dry-run | **ACCEPTED as failure-extraction / asset-contract prototype** | `ef3270d` (code `84731dd`) |
| M02 passive structured observation | **MERGED** — AgentGate PR #66, merge SHA `05ad0d2` | `d7a6291` (validated candidate) |
| M03 | structured work metadata and shared finalization implemented locally | rollout unverified |
| M04 | offline DeepInfra `failure_index` pilot verified | live discovery open |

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
| **AC-05** — 3 reproducible / 10 deferred / 5 out-of-scope | M03–M04 |
| AC-03 broader default-path bypass | deferred pending a demonstrated need |
| AC-07 scoped discovery | M04 |
| Claude runner coverage | deferred |
| Retention policy | **consumer-defined by design** |

## Operational follow-up

The default bot policy grants write access to `memory/experience/`. The runners
exclude the prefix from generic recall, including with a custom read grant.
Production rollout and the first live persistence check remain unverified.

The turn-history follow-up uses platform message identity and a separate tool evidence
archive. Scripted runner tests cover restart, redelivery, Local trimming, Fireworks
compaction, and session close. The existing temporary-store size measurements predate
the evidence archive.

The [M04 pilot](plan.md#m04-offline-pilot) reproduced and corrected one false
positive and one missed failure after restart. The live runner still falls back
to transcript text after restart. Runtime discovery remains gated on a trusted
logical-session binding, authorized reads, and evaluation with representative tasks.

Open-model runners now report successful file operations to the existing AgentDB work
log and directory tracker. Session summaries and turn outcomes keep their existing
lifecycle. Capture records a repository when its configured workspace is a Git root.
Scratch paths inside another checkout leave the repository unknown.
