# SPEC-007 — AgentDB governed memory (parent assets, passive observation, discovery)

**Status:** approval-required (Phase 1+2 deliverable). **No implementation until approved.**
**Evidence base:** [`../agentdb-runtime-assessment.md`](../agentdb-runtime-assessment.md) @ `b59cb3f`.
**Supersedes as governing input:** [`../agentdb-scoped-learned-knowledge.md`](../agentdb-scoped-learned-knowledge.md)
(not deleted; its deferred milestones are re-scoped here, its open questions stay open on its own record).
**Base commit:** `b59cb3f` · **Installed agentdatabase:** 0.10.0 (`4faba34`).

---

## 1. Problem (measured, not asserted)

The assessment measured, across 38 sessions / 5 months:

| Fact | Figure | Ref |
|---|---|---|
| Durable facts written by AgentDB since 2026-11-25 | **0** | §12.5 |
| Write paths that are open | **0 of 4** | §14.2 |
| Retrievals that returned only bookkeeping | **78%** (rest returned nothing) | §3.2 |
| Tool failures that reached memory | **0 of 617 strict** | §4.5 |
| Persisted turn fields that are wrong/degenerate | **4 of 6** | §3.4 |

Cause is not AgentDB's algorithms; it is that **observation was wired to the assistant's prose**
(`_extract_files` regex, `key_fact[:120]`, `files_written=[]`) while the authoritative record —
the tool stream — was never read (§5.4, §13.5), and the only durable write
(`write_compaction_summary`) is unreachable (§14.1 G2).

## 2. Decisions accepted by the human owner (inputs, not proposals)

| ID | Decision |
|---|---|
| DEC-901 | AgentDB remains lightweight, programmable, governed memory infrastructure. |
| DEC-902 | Retain authorization, provenance, metadata, relationships, explicit memory operations. |
| DEC-903 | Remove automatic scoring, reinforcement, decay, conflict interpretation and consolidation **from the default execution path**; preserve compatibility. |
| DEC-904 | Reuse AgentGate's existing `prepare_turn_async`/`finalize_turn_async` lifecycle and `core/injection.py` framework. No new injection mechanism. |
| DEC-905 | Passive observation comes from **actual execution outcomes**, never assistant-prose heuristics. |
| DEC-906 | Emit **compact parent assets** keyed to existing task/turn identifiers, referencing durable execution evidence. |
| DEC-907 | Do not reactivate compaction summaries or checkpoint bookkeeping to generate memories. |
| DEC-908 | Distinguish **execution evidence**, **agent claims**, **reusable knowledge** as three separate record classes. |
| DEC-909 | Provisionally: archives/JSONL = evidence; SQLite = discoverable assets. Overhead must be validated before any storage change. |
| DEC-910 | Developer-placed hooks, customizable operation routing, lightweight discovery. |
| DEC-911 | Capability selection, recovery and injection policy stay in AgentGate. |

## 3. Reconciliation with current code (what already exists vs what must be built)

| Requirement | Reality at `b59cb3f` | Action |
|---|---|---|
| Neutral store with no scoring | `db.assets` (0.10.0, `9e35279`) already provides `put/get/find/relate/related/expire/rank_by` with *no* scoring, ordering by insertion and explicit relations | **USE AS-IS** (DEC-902/903) |
| Explicit memory operations | `AssetAPI.put/delete/expire` delegate to `AgentDB.write` → permissions + audit preserved | **USE AS-IS** |
| Provenance & metadata | `write(kind=, repository_id=, task_type=, observed_at=, session_id=)` already accepted (`client.py:783-804`) | **USE AS-IS** |
| Relationships | `relate(from,to,kind)` stored as `relation:<kind>:from->to` records, no schema change | **USE AS-IS** |
| Structured execution facts | `ToolResult(text, status, failure_kind, outcome)` from `tool.execute`, plus `ExecutionLog`/`ExecutionRecord(tool_call_id, tool, status, failure_kind, executed)` | **CONSUME** (DEC-905) |
| Single tool hook point | `_run_handler(tool, args)` in deepinfra:994, fireworks:618, local:621 | **HOOK HERE** |
| Recall path | `prepare_turn_async` + `build_turn_injections` + `ASSET_SCOPES` | **REUSE** (DEC-904) |
| Prose metadata | `files_written=[]` (3 runners), `_extract_files` regex, `key_fact[:120]` | **REMOVE** (DEC-905) |
| `write_compaction_summary` | called from 3 runners, unreachable, 0 rows | **LEAVE DEAD; do not revive** (DEC-907) |
| Scoring/reinforce/decay/conflicts/consolidation | still on the `retrieve()` path and the startup sweep | **BYPASS from default path; keep code** (DEC-903) |

**No new agentdatabase release is required for the core milestone.** 0.10.0 already exposes every
mechanism; what is missing is a *producer*.

## 4. Contracts

### 4.1 Three record classes (DEC-908)

| Class | Meaning | Where it lives | Written by |
|---|---|---|---|
| **E** — execution evidence | verbatim tool call + result + status, one operation | existing archive / `_artifacts` (sha256) | AgentGate (already) |
| **C** — agent claim | what the agent said it did or concluded | existing archive (assistant messages) | AgentGate (already) |
| **K** — reusable knowledge | a compact parent asset: trigger, action, scope, evidence refs | AgentDB via `db.assets.put` | **this spec** |

A **K** asset must reference at least one **E**. A **K** asset never restates **C** as fact.

### 4.2 Parent asset schema (DEC-906)

Stored as one `db.assets.put(key=…)` under `memory/knowledge/<repository_id>/<kind>/<slug>`, value:

```json
{
  "kind": "tool_lesson | failure_recovery | environment_fact | file_fact",
  "trigger":   "≤200 char condition under which this applies",
  "action":    "≤200 char what to do",
  "scope":     {"repository_id": "...", "task_type": "...", "tool": "Bash"},
  "evidence":  [{"session_id": "...", "message_index": 412, "tool_call_id": "call-...", "artifact_id": "<sha256|null>"}],
  "observed_at": "<iso8601>",
  "producer": "agentgate.passive.v1"
}
```

Compact by construction: **≤1 KB per asset, ≤1 asset per (trigger, scope) pair per session.**
Key is derived from a content digest so a repeated observation **replaces** rather than duplicates
(agentdb `put` is key-addressed; the 11-duplicate defect of §4.2 cannot recur).

### 4.3 Passive capture contract (DEC-905, DEC-910)

Called from `_run_handler` **after** the tool returns, never before, never on prose:

```
on_tool_outcome(*, session_id, turn_num, tool_call_id, tool, args, result: ToolResult) -> None
```

Invariants:
- **No model interaction** (frozen requirement). Deterministic string/JSON work only.
- Emits a candidate only when `result.status == "failed"` **or** the operation is on the
  developer-configured routing table (§4.4). Successes are otherwise ignored.
- Resolves `evidence` from `(session_id, message_index, tool_call_id)` already present in the
  archive — no new evidence store (DEC-909).
- Bounded: at most `AGENTGATE_MEMORY_MAX_ASSETS_PER_SESSION` (default 20) per session; drops the
  oldest candidate rather than growing.
- Never raises into the tool path; a failure is logged and the turn continues.

### 4.4 Operation routing (DEC-910)

Developer-editable table (code constant + optional YAML), default:

| Tool | Operation matcher | Candidate kind |
|---|---|---|
| `Edit` | `status=failed`, `failure_kind=old_string_missing` | `tool_lesson` |
| `Read` | `status=failed` | `tool_lesson` |
| `Bash` | `status=failed` ∧ exit≠0 | `failure_recovery` |
| `Bash` | `command_not_found` ∧ same token seen ≥2× in session | `environment_fact` |
| any | developer-registered `hook(tool, args, result)` | as declared |

Routing is **data**, not branches: adding a row must not require touching a runner.

### 4.5 Discovery (DEC-910)

`db.assets.find(prefix=…)` + `related()` — insertion order, no ranking, no embedding, no LLM.
AgentGate surfaces candidates to the model through the **existing** `memory_records` asset in
`core/injection.py`; selection policy (which repository, which task type, how many) is AgentGate's
(§DEC-911) and lives in `ASSET_SCOPES`/`build_turn_injections`, unchanged in shape.

## 5. Scope

**In scope (this spec):** record classes; parent asset schema; the `on_tool_outcome` hook and its
routing table; replacing prose-derived metadata; writing K assets through `db.assets`; discovery
through the existing injection framework; removal of scoring/reinforce/decay/conflict/consolidation
from the *default* path while keeping the code; validation against the 38-session dataset.

**Out of scope:** any agentdatabase release; new tables or schema migrations; embeddings;
consolidation or synthesis; episode replay; capability selection and recovery logic (stay in
AgentGate per DEC-911); deployment, merge or paid inference.

## 6. Invariants

1. No write occurs without at least one resolvable evidence reference.
2. A retrieval that finds no K asset is free: no audit row, no count increment.
3. Default execution path performs **no** scoring, reinforcement, decay, conflict interpretation
   or consolidation. Existing `retrieve()`/lifecycle code remains importable and callable.
4. `report_directories`, `record_turn_context`, `_extract_files`, `key_fact` produce no persisted
   asset.
5. Passive capture performs zero model calls and adds no latency beyond one JSON assembly.
6. Permissions and audit continue to apply: all writes go through `AgentDB.write`.
7. Every K asset is reproducible from its evidence reference in a fresh process.

## 7. Milestones

| ID | Goal | Depends on |
|---|---|---|
| **M01** | Record classes + parent asset schema + `db.assets` writer (no hooks yet); validation harness over the 38-session dataset and the 18 reconstructed assets (dry-run: assert derived keys/values, write to a temp store only) | — |
| **M02** | `on_tool_outcome` hook in the three serverless/local runners, routing table, evidence resolution, session cap | M01 |
| **M03** | Remove prose metadata producers; bypass scoring/decay/conflict/consolidation on the default path behind a compatibility flag | M02 |
| **M04** | Discovery through `core/injection.py`; measure overhead (§DEC-909) before any storage decision | M03 |

## 8. Acceptance criteria

| ID | Criterion | Deterministic check |
|---|---|---|
| AC-01 | A K asset cannot be written without a resolvable evidence ref | unit test asserts rejection |
| AC-02 | Repeated identical observation produces 1 record, not N | same session replayed twice → `find` returns 1 |
| AC-03 | Default path performs no scoring/decay/conflict/consolidation | assert no call into `retrieve`, `run_sweep`, `consolidate` on the hot path |
| AC-04 | Passive capture makes no model call | patch the provider client; assert zero invocations |
| AC-05 | Derived assets over the 38-session dataset match the 18 reconstructed assets (dry-run) | golden comparison, ≥14/18 exact trigger+scope match |
| AC-06 | Capture failure never fails a turn | inject raising hook; turn completes |
| AC-07 | Discovery surfaces K assets only for the matching repository/task | 2-repo fixture |
| AC-08 | Removal of prose producers changes no other persisted field | diff of audit payloads before/after |

## 9. Open questions (human decision required before M02)

| ID | Question | Options | Recommendation |
|---|---|---|---|
| Q-01 | Where does `turn_num` come from for a tool call? Today `record_turn_context` uses an in-memory counter that resets per process (§3.4). | (a) in-memory counter; (b) derive from archive message index; (c) explicit emit at `prepare_turn` | **(b)** — archive index is durable and already referenced by evidence |
| Q-02 | Should `Bash command_not_found` dedupe per session or per repository? | session / repo / both | **repo**, with session as evidence; environment facts outlive a session |
| Q-03 | Does removing scoring from the default path break `/conflicts`? | keep command, no default writes / remove command | **keep command, no default writes** (DEC-903 compatibility) |
| Q-04 | Is `≤1 KB` per asset the right compactness bound? | 512 B / 1 KB / 2 KB | **1 KB** — matches `_MAX_EPISODIC_VALUE_CHARS` behaviour without truncating evidence ids |

## 10. Non-goals recorded to prevent drift

- No automatic consolidation, synthesis, promotion thresholds, shadow replay (assessment §5.7).
- No revival of compaction summaries or checkpoints (DEC-907).
- No embeddings, no semantic scoring on the pass path (DEC-903).
- No changes to the Open question answers in `agentdb-scoped-learned-knowledge.md`; that spec's
  deferred milestones are not resumed here except where explicitly restated above.
