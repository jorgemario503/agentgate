# AgentDB — subtraction-oriented architecture assessment

**Scope:** read-only review of the installed source (`agentdatabase 0.10.0`,
7,849 LOC across 34 modules) and AgentGate's actual usage of it. No changes made.

**Verdict in one line:** AgentDB is a small asset store wrapped in roughly twice
its weight in opinion about how agents should remember. The specification asks
for the store. Most of the work is removal, not construction.

The tables below also reveal a second conflicts table and a consolidation-state
table, so the "one table" summary is only true of the primary record shape.

---

## 1. What the schema actually is

One table, `memories`, with **34 columns** built by 21 incremental migrations
(`core/store.py:19-60`). The original 17 were mechanism; the 17 added later are
mostly strategy:

| Kind | Columns | Belongs in |
|---|---|---|
| **Mechanism** | `id, key, value, origin, agent_id, version, archived, created_at, session_id, workspace_id, repository_id` | AgentDB |
| **Provenance evidence** | `producer, derivation, approval, observed_at` | AgentDB (as opaque evidence) |
| **Consumer policy baked in** | `trust_level, confidence, retrieval_count, last_retrieved, inferred, consolidated` | consumer |
| **Task-domain specific** | `environment, task_type, effective_from, effective_until, canonical_fingerprint, source_record_ids, conflict_id, expiry_time, entities, working_dirs` | consumer or a relationship table |

The `kind` column defaults to `'source'` — AgentGate's own code comments note it
"cannot tell a compaction checkpoint from an episodic fact", so callers classify
by parsing key strings. That is a schema that grew by accretion, not design.

## 2. Where the intelligence is hard-coded

**Ranking is mandatory and opinionated** (`retrieval/algorithm.py:71-93`):

```
weight_provenance, weight_recency (0.25), weight_confidence (0.25),
recency_lambda=0.01 (~69-day half-life), causal, semantic, workspace
```
A composite score is computed on **every** `retrieve()` call and sorted
descending. A caller who wants "give me all matching records, I will rank them"
must pass weights to neutralise it or slice results itself. **This is exactly
what the new spec says must be the consumer's job.**

**Lifecycle is opinionated** (`governance/lifecycle_manager.py`, 688 LOC):
`_should_auto_consolidate` fires at 7 days / 10 sessions; `run_sweep`,
`reinforce`, `_lc_cluster` (word-overlap clustering), `_merge_compatible`,
`_build_canonical`. Reinforcement and decay are *applied inside the store*.

**LLM calls live inside the library.** `consolidate(llm_fn=...)` is threaded
through `lifecycle_manager.py:555` and `adapters/middleware.py:961`. AgentDB
currently *calls a model* to synthesise canonical records. The new spec says
AgentDB must not decide how agents remember — an embedded memory library with a
pluggable LLM synthesis path is the opposite of that.

## 3. What AgentGate actually uses

Measured across `core/` and `runners/`:

| API | Call sites |
|---|---|
| `write` / `read` | 8 |
| `write_compaction_summary` | 3 |
| `select_unique` | 1 |
| `retrieve` | 1 |
| **`AgentDBMiddleware`** (`prepare_turn_async`, `finalize_turn_async`) | the real surface |

Of **22 public `AgentDB` methods**, AgentGate calls **5**. Unused by AgentGate:
`approve_authority`, `revoke_authority`, `delete`, `ingest_turns`,
`purge_session`, `consolidate`, `validate_canonicals`, `retrieve_by_entities`,
`render_context`, `record_outcome`, `register_reconciliation_handler`,
`dispatch_reconciliation_trigger`, plus the whole `gateway/`, `notifications/`
and `interface/mcp_server.py` layers.

That is not an argument for deletion — other consumers may use them — but it
does mean **AgentGate cannot regress** on most of any removal.

## 4. Dependencies

- SQLite: stdlib. Good.
- `pyyaml`: only dependency. Fine.
- OpenAI-compatible HTTP: present via `providers/consolidation.py` and the
  `llm_fn` path. **Removable from the core.**

## 5. Proposed minimal architecture

```
assets          id, key, value, type, agent_id, created_at, updated_at,
                version, archived                 (mechanism)
provenance      asset_id, origin, producer, evidence(json), observed_at
                                                (evidence, not trust)
relations       from_id, to_id, kind, metadata  (explicit associations)
authorization   asset_id, principal, capability (who may read/approve)
```

Four tables instead of one 34-column table plus a conflicts table plus a
consolidation-state table. Mechanisms only:

- **CRUD** — `put/get/delete`, with `version` incremented on write.
- **Explicit expiration** — `expires_at` is a *stored field*; nothing sweeps it
  automatically unless the caller asks.
- **Retrieval** — `find(filter)`, `related(id, kind)`, and **optional**
  `rank(records, scorer)` where the scorer is caller-supplied. No default
  weights. A caller that wants no ranking gets insertion order.
- **Relationships** — explicit edges. No inference, no clustering.
- **Provenance** — stored verbatim. AgentDB never converts it to a trust score.

## 6. API changes and compatibility

| Change | Compatibility |
|---|---|
| `retrieve()` keeps its signature; scoring becomes opt-in via a `strategy=None` default | **Breaking for callers relying on default ordering** — AgentGate is one of them, and it currently relies on `prepare_turn_async` ordering |
| `lifecycle_manager` moves out to a consumer package | Breaking; AgentGate's `end_session` calls `run_consolidation` (already optional) |
| `llm_fn` stays in the middleware, not the store | Compatible |
| Gateway / notifications / MCP server move to separate distributions | Compatible for AgentGate (unused) |

Only the first is a genuine risk. Mitigation: ship the old ordering as
`agentgate`-side code, or keep a `RankingStrategy.default()` that reproduces
current weights so existing callers are unchanged while new callers opt out.

## 7. Removable complexity (ranked by confidence)

| Item | LOC | Confidence |
|---|---|---|
| `notifications/` (Slack/email dispatch) | 97 | **High** — no relation to memory |
| `interface/mcp_server.py` | 96 | **High** — separate distribution |
| `embeddings/` (vector store, provider, text) | 466 | Medium — optional ranked retrieval may want it, but it is not required by the spec |
| `gateway/` (adapter indirection) | see §10 | Medium — indirection over the store |
| `lifecycle_manager` (to consumer) | 688 | **High by spec**, medium by risk |
| Default scoring weights | ~120 | **High by spec** |
| 17 strategy columns | schema | Medium — needs a migration |

## 8. Phased plan

1. **Measure, don't move.** Add tests that pin current behaviour for
   AgentGate's 5 call sites. No production change.
2. **Make ranking opt-out** with an unchanged default. Zero-risk, immediately
   satisfies the spec's clearest requirement.
3. **Split `lifecycle_manager` and `notifications` into separate packages.**
   AgentGate already treats consolidation as optional.
4. **Schema v2** with the four tables, behind a migration that preserves all
   existing rows. This is the only irreversible-feeling step and it should come last.

## 9. Open questions before any implementation

1. Is the `gateway/` layer load-bearing for the permission model, or pure indirection?
2. Do other AgentDB consumers (outside this repo) rely on default ranking order?
3. Should `expiry_time` become `expires_at` with cleanup as an explicit call,
   or stay implicit?
4. Is the semantic/embedding path in scope for "optional ranked retrieval", or
   should it leave the library entirely?

## 10. What I did not do

No implementation, no changes to AgentDB or AgentGate's integration. This is
source inspection plus one measurement (AgentGate call counts). `gateway/` was not line-counted; `embeddings/` was (466 LOC).
