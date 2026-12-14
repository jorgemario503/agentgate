# SPEC-007 — AgentDB governed memory (parent assets, passive observation, discovery)

**Status:** M01 prototype accepted, M02 merged with first live capture verified on DeepInfra, M03 cleanup merged with rollout unverified, M04 open. See [current status](status.md).
**Review guide:** [What to review](status.md#what-to-review) maps spec milestones and adjacent harness phases to their evidence and next acceptance checks.
**Evidence base:** [`../agentdb-runtime-assessment.md`](../agentdb-runtime-assessment.md) @ `b59cb3f`.
**Supersedes as governing input:** [`../agentdb-scoped-learned-knowledge.md`](../agentdb-scoped-learned-knowledge.md)
(not deleted; its deferred milestones are re-scoped here, its open questions stay open on its own record).
**Original assessment:** `b59cb3f` with AgentDB 0.10.0 (`4faba34`). AgentGate now requires
`agentdatabase>=0.11.0`. For the implemented capture contract, see §B5 and
the [activation guide](milestones/M02-passive-observation/attempts/attempt-001/operations.md).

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

The original assessment assumed a producer could use the candidate 0.10.0 API. M01 found
that API appended duplicate live records. AgentDB 0.11.0 supplied atomic replacement (§A2).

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

The original capture proposal below is superseded by the implemented M02 contract in §B5.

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

The M04 pilot selects parent assets through authorized `db.assets.find(prefix=…)`
using a trusted work-item repository and task. It delivers matching trigger/action
pairs through the existing `memory_records` injection. Generic recall excludes
`memory/knowledge/`. See the [pilot results](plan.md#m04-scoped-knowledge-discovery-pilot).

`db.assets.find(prefix=…)` + `related()` — insertion order, no ranking, no embedding, no LLM.
AgentGate surfaces candidates to the model through the **existing** `memory_records` asset in
`core/injection.py`; selection policy (which repository, which task type, how many) is AgentGate's
(§DEC-911) and lives in `ASSET_SCOPES`/`build_turn_injections`, unchanged in shape.

## 5. Scope

**In scope (this spec):** record classes; parent asset schema; the `on_tool_outcome` hook and its
routing table; replacing prose-derived metadata; writing K assets through `db.assets`; discovery
through the existing injection framework; removal of scoring/reinforce/decay/conflict/consolidation
from the *default* path while keeping the code; validation against the 38-session dataset.

**Out of scope:** new tables or schema migrations; embeddings;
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
| **M02** | Structured observation in the three open-model runners, with bounded turn records and durable evidence | M01 |
| **M03** | Use confirmed file-tool results for work context and share turn finalization. Broader default-path bypass is deferred. | M02 |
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

---

# Amendment 1 — M01 findings resolved (2026-12-06)

M01 code is preserved at `84731dd`. AgentDB 0.11.0 fulfilled M02's upstream prerequisite
in §A2. Amendment 2 supersedes the proposed promotion and relation rules in this amendment.

## A1. Q-05 resolved — three levels, not one key set

**Decision (owner):** do not target 25 keys. Distinguish three levels and keep them separate.

| Level | Identity | Cardinality | Bounded by |
|---|---|---|---|
| **Occurrence** | one tool execution | 1 per executed call | the archive (already) |
| **Experience** | one task/turn | 1 per `(session_id, turn)` | the archive (already) |
| **Reusable knowledge** | one recurring condition in scope | small, discovered | *not* evidence count |

**Consequences, binding on M02:**

1. An **occurrence** is never a stored asset. It stays the `E` record in the archive; a
   knowledge asset *references* it (§4.1 unchanged).
2. A **turn-level parent experience** is the storeable unit: one record per
   `(session_id, turn_num)` summarizing what that turn's tool calls actually did (counts by
   status, the distinct failure kinds, the evidence span). It is bounded by construction —
   one per turn.
3. **Reusable knowledge is derived from repetition, not asserted per occurrence.** The
   M01 builders emit one asset *per failed call*, which is wrong: 577 observations collapsed
   into 237 copies of a single key (measured, §A5). M02 must emit a knowledge asset only
   when the same `(kind, scope, tool, failure_kind)` is observed at least
   `RECURRENCE_THRESHOLD = 2` times, and must record the **distinct** occurrences it saw.
4. **Evidence lists are bounded.** `MAX_EVIDENCE_REFS = 8` per knowledge asset, plus
   `occurrence_count`. Beyond the cap, older refs are dropped from the *list* while the
   count and the relationship records (§A1.5) preserve discoverability. A refused reference
   is not a silent truncation: the asset records `evidence_omitted: true`.
5. **Recurrence is discovered through relationships, not by scanning evidence arrays.**
   Each occurrence is linked to its knowledge asset with
   `db.assets.relate(occurrence_key, asset_key, "instance_of")` — the existing relation
   mechanism (0.10.0), no schema change. Discovery of "which turns hit this" then reads
   relations rather than parsing a growing list.

**Supersedes:** §4.2's implicit "one asset per observation" and M01's builder output shape.

## A2. Q-06 resolved — atomic replacement belongs in AgentDB

**Decision (owner):** atomic upsert/replacement belongs in AgentDB; no permanent host-side
retirement workaround.

Current behaviour (measured, §A4): `AgentDB.write` **appends**. Two writes to one key leave
two live rows *and* create a `temporal` conflict, because `ConflictDetector.check` fires
before insert. `assets.put` inherits this; `_retire_previous` in `core/memory/assets.py`
compensates from the host, which the owner rejects as permanent.

**Minimal upstream change — see §A3.** AgentGate's `_retire_previous` becomes temporary and
is removed when the upstream change lands.

> **Resolved.** Upstream shipped `db.assets.put(..., replace=True)` in agentdatabase 0.11.0
> (`c4e4a6b`, published). `_retire_previous` was removed in M02 subtraction S3 and no longer
> exists in the codebase. This paragraph is retained as the record of the decision, not as a
> description of current code.

## A3. Proposed minimal upstream change (agentdatabase)

**One optional keyword on `write`, one store method, no schema change.**

```
AgentDB.write(..., replace: bool = False)
```
- `replace=False` (default): unchanged in every respect — same conflict detection, same
  append semantics, same audit. Legacy compatibility is the default.
- `replace=True`: **skips conflict detection entirely** (this is the "no implicit conflict
  detection on the neutral path" requirement), then calls a new store method
  `MemoryStore.write_replacing(record)` which performs, in one `BEGIN IMMEDIATE`
  transaction:
  1. `UPDATE memories SET archived = 1 WHERE key = ? AND archived = 0`
  2. `INSERT OR REPLACE` the new record (reusing `_INSERT_SQL` and `_record_params`)
  3. preserve the prior row(s) — archiving, never deleting

**Why this is minimal rather than a design change:**
- The transactional shape already exists: `MemoryStore.write_canonical_atomic`
  (`store.py:276-330`) is a `BEGIN IMMEDIATE` block that inserts one row and archives others.
  The new method is that shape with a `WHERE key =` instead of a source-id list.
- The partial unique index `ux_memories_canonical_fp` is scoped to
  `kind='derived_canonical'` (verified on the installed schema), so replacement of ordinary
  keys cannot collide with it.
- Authorization, provenance, trust derivation and the `EVENT_MEMORY_WRITE` audit row stay in
  `write` **before** the new branch — unchanged.
- `assets.put(..., replace=True)` simply forwards the flag. No new public module.

**Estimated size:** ~35 LOC in `client.py` (branch + audit unchanged) and ~25 LOC in
`store.py` (`write_replacing`), plus tests. **Deferred:** idempotency by content digest
(needs a column or index — explicitly out of scope for the minimal change).

**Acceptance for the upstream change** (proposed, for the agentdb spec owner):
the repeat-write probe must yield one live row, zero conflict rows, and one audit row per
write, on both `write(replace=True)` and `assets.put(..., replace=True)`.

## A4. Failure-rate reconciliation (corrects M01 §Dry-run)

Recomputed from the same archives; the earlier `614 / 19,319` was a stale run of an early
classifier and **must not be cited**.

| Measure | Value |
|---|---|
| History files read | 36 |
| `tool` messages on disk | **19 368** |
| Observations derived | 19 368 (0 unpaired) |
| Strict failures (narrow classifier) | **617** |
| **Failure rate** | **617 / 19 368 = 3.19%** |
| Loose marker grep | 641 |
| Loose hits rejected by the classifier | 24 |
| Successful results merely containing "error" | 2 119 |

**Reconciliation with the assessment's 3.4–4.7%:** the assessment counted by tool, giving
Bash 4.7% (current cohort) / 3.4% (earlier) and Read 7–11%. The 3.19% here is the *all-tool*
rate, which is lower because Edit (1.4%) and Write (0%) make up a large share. Both numbers
are correct for their denominators; **3.19% is the one this spec may cite**, and only for
"all tools, strict markers, archive-derived".

The 24 rejections are the classifier working: source files, `.venv` paths, docs, and pytest
output that quotes "Traceback". This is the measured justification for keeping historical
marker extraction subordinate to live structured observation (§A7).

## A5. Complete parent record size, including evidence

Measured on the real archives:

| Shape | Bytes |
|---|---|
| One occurrence, one evidence ref | p50 **459**, max 466 |
| One evidence ref, alone | ~118 |
| Worst key (237 occurrences) **keeping every ref** | **28 498** |

So the M01 report's "max 501 B" was true only because each asset carried exactly one ref.
Carrying all evidence unboundedly breaches the 1 KB target by ~28×. §A1.4's cap of 8 refs
bounds it at ≈459 + 7×118 ≈ **1 285 B** if all eight are present; the accepted target is
therefore stated as **≤1 KB of summary + ≤8 evidence refs**, and the 1 KB figure applies to
the summary fields exactly as Q-04 intended.

## A6. Reference stability after restart — verified

| Property | Result |
|---|---|
| History round-trip (`JsonFileHistoryStore.save` → `load`) | **byte-identical**; sampled `(index, tool_call_id)` pairs all resolve |
| Compaction projection mutates the archive | **no** — 1 096 messages in, 1 096 out, `archive_indices` 0…1095 contiguous |
| `tool_call_id` present on `tool` messages | 245/245 in the largest archive, 19 368/19 368 overall |

These measurements covered the original snapshot and DeepInfra's append-only
projection. Local and Fireworks can rewrite active history during trimming or
compaction. New records therefore index a separate evidence file (§B5).

## A7. Historical extraction stays separate from live observation

Two distinct code paths, two distinct trust levels, never merged:

| | Historical (M01) | Live (M02) |
|---|---|---|
| Module | `core/memory/derive.py` | new `on_tool_outcome` hook |
| Input | archived `tool` message text | `ToolResult.status` / `failure_kind` / `outcome` |
| Provenance | `inferred: true`, `producer: agentgate.passive.v1/archive` | `inferred: false`, `producer: agentgate.passive.v1/live` |
| Purpose | offline coverage measurement, fixture validation | production capture |

A knowledge asset records which producer observed it, so an archive-derived inference can
never be mistaken for a measured execution outcome.

## A8. Was the 18-asset criterion satisfied? — **No. Corrected.**

The original AC-05 read "≥14/18 exact trigger+scope match". **It was not met and must not be
claimed.** What M01 actually delivered:

| Claim | Status |
|---|---|
| 18 fixtures are parseable and readable | **satisfied** (test) |
| ≥8 of 18 fall inside a *category* this milestone models | **satisfied** (weak, category-level only) |
| Exact trigger+scope reproduction of ≥14/18 | **NOT satisfied** |
| Broader memory model (instructions, reflections, inference outcomes) validated | **NOT satisfied** |

Reason: 13 of the 18 fixtures are lessons requiring *why* something failed (A7 failure-index
mechanism, A8 harness defect, A11 noise judgement). M01's builders emit condition-shaped
text from `failure_kind` alone and cannot reproduce them. This is a modelling gap, not a
test-tuning problem.

**Revised AC-05:** exact reproduction is replaced by a **three-way classification** of each
fixture — `reproducible` (an occurrence/parent asset can carry it), `deferred` (a builder
this milestone does not implement: instructions, reflections, inference outcomes), or
`out-of-scope` (agent claims, architecture notes) — with the counts recorded. The M01 result
is recorded below as the baseline.

**M01 baseline classification (recorded, not a pass/fail):**

| Bucket | Count | Fixtures |
|---|---|---|
| `reproducible` — a turn/kn<｜place▁holder▁no▁660｜> asset can carry it from a structured outcome | **3** | A4 environment (`timeout` absent), A17 failure-recovery (chained command), A18 env fact |
| `deferred` — needs a builder this milestone does not implement | **10** | A1, A2, A3 (tool-selection statistics), A5, A6, A7, A8, A15 (harness/mechanism defects), A11, A12 (process/scope judgements) |
| `out-of-scope` — agent claims or architecture notes | **5** | A9, A10, A13, A14, A16 |

So M01 validates **3 of 18** fixtures end-to-end and explicitly defers 10. Any future claim
of fixture coverage must quote these three numbers, not a single ratio. M01 remains a valid *failure-extraction* milestone; it
never validated the whole memory model, and this amendment says so.

## A9. Milestone changes

| ID | Change |
|---|---|
| M02 | Adds bounded turn-experience records and a live provenance tag. Amendment 2 removes threshold-based promotion and automatic occurrence links. |
| M03 | Replaces the prose metadata producers (`files_written=[]`, regex `files_read`, `key_fact[:120]`) with verified file activity and removes the per-runner finalization wrappers. The planned default-path bypass is deferred. M02 already removed `_retire_previous`. |
| M04 | Measures recurrence discovery via relations (not evidence arrays) |

## A10. Open questions

| ID | Question | Recommendation |
|---|---|---|
| Q-07 | Is `RECURRENCE_THRESHOLD = 2` right, or should it be configurable per kind? | 2, configurable, default 2 |
| Q-08 | Should `evidence_omitted` refuse the write instead of recording a flag? | record the flag; refusing loses the count |
| Q-09 | Who owns the agentdatabase PR for §A3? | human decision — out of scope for this spec's implementation |

---

# Amendment 2 — Q-07…Q-09 resolved; M01 accepted as prototype; M02 prepared

**Status:** approved decisions incorporated. M01 code is preserved at `84731dd`.
M02 merged at `05ad0d2`.

## B1. Q-07 resolved — recurrence is metadata, never promotion

**Decision (owner):** remove automatic knowledge creation based on `RECURRENCE_THRESHOLD`.
Recurrence is *discoverable metadata*, not a knowledge-promotion policy. Interpretation stays
consumer-defined.

This **withdraws Amendment 1 §A1.3** (the "emit at ≥2 occurrences" rule) and §A10 Q-07.
What replaces it:

| Concept | Becomes |
|---|---|
| Recurrence | a **fact recorded on the occurrence/experience**, not a gate |
| Promotion to knowledge | **no automatic rule in AgentDB or in the capture hook** |
| Who decides a pattern is knowledge | the consumer (AgentGate policy, a developer hook, a later milestone) |

Concretely:
- The capture hook records **every** observation (success and failure) as bounded structured
  facts, and computes `seen_count` for an `(kind, scope, tool, failure_kind)` tuple as
  **derived metadata** — readable, never a write trigger.
- `core/memory/build_*` remain available as pure functions a consumer may call. **Nothing
  calls them automatically.**
- There is no `RECURRENCE_THRESHOLD` constant anywhere in the implementation.

## B2. Q-08 resolved — bounded refs, explicit omissions, full recoverability

**Decision (owner):** bounded evidence references with explicit omitted counts are acceptable
**provided all evidence remains recoverable** through authorized queries or archive references.
Avoid unbounded arrays **and unnecessary materialized relationships**.

Binding rules:

1. An asset stores at most `MAX_EVIDENCE_REFS = 8` references plus
   `occurrence_count` and `evidence_omitted` (integer).
2. Every captured occurrence is recoverable from `archive_ref`. `message_index`
   and `tool_call_id` identify the entry in that file. Legacy records resolve
   against conversation history while the corresponding message remains there.
3. **No `relate()` call is made per occurrence.** Amendment 1 §A1.5 proposed an
   `instance_of` relation per occurrence; that is precisely the "unnecessary materialized
   relationship" the owner excludes. Relations stay available as an explicit, developer-chosen
   operation (DEC-910), never automatic.
4. `evidence_omitted > 0` means: the asset is a **summary** and the archive is authoritative.
   Consumers must not read a bounded list as a census.

**Withdrawn:** Amendment 1 §A1.5 as an automatic mechanism, and §A10 Q-08 (answered: record
the count, do not refuse).

## B3. Q-09 resolved — upstream owner assigned

**Decision (owner):** a dedicated AgentDB agent implements atomic replacement upstream.
AgentGate **preserves the current candidate and does not expand the host workaround.**

Consequences:
- `core/memory/assets.py::_retire_previous` is **frozen as-is**: it is not extended, not
  generalised, and not used for any new key family in M02. *(Resolved: removed entirely in
  subtraction S3 once upstream `replace=` shipped; see the note in §A2.)*
- `put_parent_asset` will call `replace=` **only if the installed agentdb exposes it**
  (feature-detected via `inspect.signature`); otherwise it keeps today's behaviour. No new
  host-side retirement logic is written.
- §A3 remains the proposal of record for the AgentDB agent. AgentGate does not implement it.

## B4. M01 accepted — scope of that acceptance

**Accepted as:** a failure-extraction and asset-contract prototype.

| Accepted | Not accepted / still open |
|---|---|
| Record classes (`EvidenceRef`/`Observation`/`ParentAsset`) | The memory **model** (instructions, reflections, inference outcomes) |
| Repository-scoped keys, neutral write path, upsert probe | 18-asset reproduction (3 reproducible / 10 deferred / 5 out-of-scope) |
| Archive derivation + narrow classifiers (617/19 368) | Any claim that assets are *useful*; no consumer has read one |
| Reference stability across restart and compaction | — |

**The original 18-asset objective stays tracked and open.** It is carried as a standing
criterion across M02–M04 (see §B6 `AC-05`). M01's acceptance does not retire it.

## B5. M02 — passive structured execution observation

**Goal:** capture every executed tool call from structured results (success **and** failure),
as bounded per-turn experience plus occurrence facts, with no model interaction, no automatic
promotion, and provenance that distinguishes live observation from archive inference.

### B5.1 Hook

DeepInfra, Fireworks, and Local call `core.memory.observe.observe_tool_call` at the
tool-result boundary. The shared buffer records the observed outcome, tool call,
provider-facing result, and original artifact ID when available.

Observation appends to an in-memory buffer without a model call or database write.
Turn finalization saves evidence to `<runner>_history/_turn_evidence/` before
writing experience. Session close can persist outstanding work as `interrupted`.
A capture failure leaves the turn running. The platform session base, runner,
thread, and message ID determine the turn key. Hosts without a message ID get a
generated ID for each new turn. Archive filenames derive from their contents, so
a retry with different results keeps both sets of evidence addressable.

### B5.2 What is stored (two levels, per B1/Q-07)

| Level | Record | Bounded by |
|---|---|---|
| Occurrence facts | in-memory per session, then the archive | session length |
| Turn experience | `db.assets.put(..., replace=True)` under `memory/experience/<session-slug>/turn-<turn-id>` | one live record per key and agent |
| Knowledge | **nothing automatic** | consumer's choice |

Repository and environment are stored as metadata. `AGENTGATE_ENV` labels runner
captures and defaults to `local`. The bundled policy allows experience writes.
Inspection requires read authorization, and all four runners exclude this prefix
from generic recall. The M04 scoped discovery pilot reads parent assets from
`memory/knowledge/`. Experience records continue to support explicit inspection.

The turn experience body includes:

```json
{
  "kind": "turn_experience",
  "turn_id": "2e2b84bf053747e2af8dfaffcaffb989",
  "archive_ref": "ollama_history/_turn_evidence/<sha256>.json",
  "calls": 7,
  "by_status": {"ok": 5, "failed": 2},
  "failure_kinds": {"old_string_missing": 2},
  "tools": {"Bash": 4, "Edit": 2, "Read": 1},
  "evidence": [ …≤8 refs… ],
  "occurrence_count": 7,
  "evidence_omitted": 0,
  "producer": "agentgate.passive.v2/live",
  "inferred": false
}
```

The serialized turn record targets 1 KiB, including up to eight inline evidence
references. If confirmed file paths would crowd out the first inline reference,
the record leaves `files` empty and uses `file_counts` for exact counts of
confirmed reads, writes, and edits with paths, including repeat operations.
The full paths and outcomes are in the archive. See the
[first live capture sample](M02-operational-assessment.md).

### B5.3 Broader scope preserved (owner requirement)

The observation is shaped so instructions, files, skills, reflections and inference outcomes
are *additional record kinds*, not a new framework:

| Kind | Source available today | M02? |
|---|---|---|
| `tool_occurrence` | `ToolResult` | **yes** |
| `file_occurrence` | `Read`/`Write`/`Edit` `outcome` payloads (`path`, `bytes_written`) | **yes** |
| `skill_occurrence` | `skill_read` tool result; `resolve_invocation` | **yes** (status only) |
| `instruction` | managed guidance selection | no — deferred |
| `reflection` | assistant conclusion, needs a claim policy | no — deferred |
| `inference_outcome` | `usage`/`ResultMessage` | no — deferred |

Adding any deferred kind is one builder + one routing row. No event bus (DEC-910).

### B5.4 Routing

| Tool | Match | Kind |
|---|---|---|
| any | structured outcome, including success, failure, denial, invalid input, skip, or interruption | `tool_occurrence` |
| any | `status == failed` | `tool_occurrence` + failure_kind |
| `Read`/`Write`/`Edit` | `outcome` present | adds `file_occurrence` facts |
| `skill_read` | always | adds `skill_occurrence` status |

Routing is a table of predicates; no per-tool branches in a runner.

### B5.5 Explicitly excluded from M02

Compaction summaries, checkpoint records, conflict interpretation, scoring, decay, promotion
thresholds, per-occurrence relations, and any change to `core/injection.py`.

## B6. Acceptance criteria (revised)

| ID | Criterion | Check |
|---|---|---|
| AC-01 | (unchanged) no asset without durable evidence | unit |
| AC-02 | repeated atomic replacement for the same key and author leaves one live row and adds zero conflicts | integration |
| AC-03 | (unchanged) default path performs no scoring/decay/conflict/consolidation | assertion |
| AC-04 | (unchanged) capture makes zero model calls | patched client |
| **AC-05** | **standing, tracked across M02–M04:** the 18 fixtures are classified 3-way and the counts are reported each milestone; exact reproduction target remains ≥14/18 **unmet** until a milestone claims it with evidence | harness |
| AC-06 | (unchanged) capture failure never fails a turn | raising hook |
| AC-07 | (unchanged) discovery scopes to repository/task | fixture |
| AC-08 | (unchanged) prose producers removed changes no other field | diff |
| **AC-09** | successful operations are recorded, not only failures | fixture: 2 ok + 1 failed → 3 occurrences, 0 knowledge assets |
| **AC-10** | no threshold constant gates a write | `grep RECURRENCE_THRESHOLD → 0`; behaviour test |
| **AC-11** | evidence ≤8 refs, `occurrence_count` and `evidence_omitted` exact | 20-call turn |
| **AC-12** | no per-occurrence `relate()` is issued | counts relation records before/after |
| **AC-13** | omitted entries remain recoverable from `archive_ref` after restart and history reduction | targeted lookup through the runner |
| **AC-14** | `replace=` used only when the installed agentdb exposes it | feature-detect test |

## B7. Resolved capture decisions

| ID | Question | Decision |
|---|---|---|
| Q-10 | When is turn experience written? | At turn finalization after archive persistence, with an interrupted-turn flush at session close. |
| Q-11 | Where do turn records live? | Under `memory/experience/`. AgentDB authorizes explicit reads. The shared recall policy excludes the namespace. |

---

# Amendment 4 — upstream MCP metadata issue tracked for 0.11.1

**Recorded 2026-12-07. Not fixed here; not an M02 dependency.**

`agentdatabase` 0.11.0 ships the MCP 2.x compatibility **fix in code** but keeps
`mcp = ["mcp>=1.0,<2.0"]` in `pyproject.toml:35`. Consequence, measured during release
verification:

| Scenario | Result |
|---|---|
| `pip install 'agentdatabase[mcp]==0.11.0'` with `mcp>=2` requested | **`ResolutionImpossible`** |
| `pip install agentdatabase==0.11.0` + `mcp>=2` installed directly | **works** — imports via the `MCPServer` fallback |
| `pip install 'agentdatabase[mcp]==0.11.0'` (mcp 1.x) | works — `FastMCP` |

So the code is 2.x-ready but the optional-dependency metadata makes that path unreachable through
the extra. Fix is one line (`mcp = ["mcp>=1.0"]`), pending a **0.11.1** patch release.

**M02 does not depend on MCP.** The AgentGate runners import `agentdb`, not the MCP server. This
is recorded so it is not rediscovered as a surprise, and so the patch release has a tracked owner.
