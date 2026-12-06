# SPEC-007 · Status

**Spec version:** 1.0 · **Approved decisions:** Q-01…Q-11 · **Upstream:** agentdatabase 0.11.0 (PyPI)

> **New agent: read `HANDOFF.md` first.**

## Milestones

| ID | State | Candidate |
|---|---|---|
| M01 contracts + writer + dry-run | **ACCEPTED as failure-extraction / asset-contract prototype** | `ef3270d` (code `84731dd`) |
| M02 passive structured observation | **MERGED** — AgentGate PR #66, merge SHA `05ad0d2` | `d7a6291` (validated candidate) |
| M03 | not started | — |
| M04 | not started | — |

## Release readiness (closed)

| Item | Result |
|---|---|
| Session-close lifecycle and buffer cleanup | **2 defects found and fixed** — a leaked buffer, and a flush ordered after the client was dropped (which the durability guard correctly refused). Unfinalized turns now persist as `interrupted`. |
| Environment metadata without invented state | Verified: `AGENTGATE_ENV` → explicit → `local`. Removed three dead `_environment` lookups that implied state no runner holds. |
| Logical key vs historical record | Documented: the **key** is durable identity, the **id** is per-version. Relations reference keys, so they resolve across versions. Consumers must persist keys, never record ids. |
| Retained bytes vs SQLite growth | Reconciled: **584 B** logical vs **1 085 B** file per archived version (**1.86×**), the gap being 4 KB-page fill and index pages. **Retention is consumer-defined** — no decay, deduplication, consolidation or deletion. |

## Upstream (agentdatabase 0.11.0)

- Tag `v0.11.0`, commit `b84b9cd`; wheel sha256 `41a4e5c0…d020` (verified installs and replaces).
- MCP 2.x compatibility fixed (`FastMCP` → `MCPServer` fallback); 12 MCP tests pass on `mcp` 2.3.0
  and the module still imports on 1.30.0.
- AgentGate dependency raised to `agentdatabase>=0.11.0`.

## Carried forward

| Item | Owner |
|---|---|
| **AC-05** — 3 reproducible / 10 deferred / 5 out-of-scope | M03–M04 |
| S5 (three per-runner `_persist_turn_experience` methods) | deferred |
| Claude runner coverage | deferred |
| Retention policy | **consumer-defined by design** |

## Not done

No merge, release, deployment or paid inference. `v0.11.0` is a local tag and a locally built
wheel; publishing requires authorization.
