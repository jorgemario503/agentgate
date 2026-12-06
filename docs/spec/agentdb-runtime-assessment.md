# AgentDB Runtime & Injection Assessment

> **Reading order.** Part I (§0–§10) is the aggregate assessment and is preserved unchanged for
> comparison. Part II (§11–§18) adds the deployment timeline, cohort recalculation and
> execution opportunities; **where the two disagree, Part II states the correction explicitly**
> (§12.6, §16-R4).

**Status:** Evidence report (read-only) · **Part I:** 2026-12-05 · **Part II (cohorts):** 2026-12-06
**Purpose:** establish, from real execution evidence, where AgentDB provides value on this
AgentGate deployment, before the final AgentDB specification is written.
**Predecessor:** `docs/spec/assessment/agentdb-runtime-assessment.md` (agentdb 0.7.0, Nov 21).
That document is superseded by this one; §8 lists what changed.

---

## 0. Method, scope and constraints

Read-only. Every database figure below came from **copies** taken before inspection:

```bash
cp agentdb-workspace/database/agentdb.sqlite /tmp/adb_ro/agentdb_copy.sqlite
cp agentdb-workspace/database/embeddings.db    /tmp/adb_ro/embeddings_copy.db
sqlite3 'file:/tmp/adb_ro/agentdb_copy.sqlite?mode=ro' ...
```

No mutation was performed against live memory: no `prepare_turn` (reinforcement),
no `lifecycle.run_sweep()`, no `consolidate()`, no `end_session()`. No code,
configuration, session file or database was modified. No inference was run.

### Evidence classes

Every claim is tagged:

| Tag | Meaning |
|---|---|
| **[M]** | **Measured** — counted in the live store, the session archive, or the source at a named commit |
| **[R]** | **Reconstructed** — inferred from code + data, not directly logged |
| **[U]** | **Unavailable** — the telemetry does not exist; stated as a gap, never guessed |

### Deployment under assessment

| Component | Value | Source |
|---|---|---|
| AgentGate | `e70ec9c` (2026-12-05) on `docs/reconcile-memory-shipped-state` | `git log -1` **[M]** |
| agentdatabase | **0.10.0**, editable install from `/Users/jm/Documents/github/agentdb` @ `9e35279` | `pip show`, `importlib.metadata` **[M]** |
| Memory root | `agentdb-workspace/` (`AGENTDB_MEMORY_DIR`) | `.env` **[M]** |
| Store | `agentdb-workspace/database/agentdb.sqlite` (4.85 MB, WAL) + `embeddings.db` (459 KB) | **[M]** |
| Profile | `profile.name: budget_optimized`, `embeddings.enabled: true`, nothing else overridden | `agentdb-workspace/config/memory.yaml` **[M]** |
| Permissions | `permissions.yaml`: `default_policy: deny` + `default_agent_scope` | **[M]** |
| `AGENTDB_ENABLED` | `true` | `.env` **[M]** |
| `AGENTDB_CONSOLIDATION_ENABLED` | **unset** → code default `false` | `.env`, `core/config.py:251` **[M]** |
| `DEEPINFRA_MAX_TOKENS` | **empty** → falls back to `DEFAULT_RESERVED_OUTPUT = 4096` | `.env`, `core/context/budget.py:36` **[M]** |

**Store file size note [M]:** 1183 pages × 4096 B, of which **502 pages (41%) are
freelist** — i.e. the 4.85 MB file is mostly *freed* records (673 `memory_write`
audit events vs 26 live rows), not retained content. JSONL/SQLite duplication and
growth figures in §3 use logical sizes, not file size.

---

## 1. What the implementation actually does

### 1.1 Lifecycle, per runner

All four runners follow the same five-call sequence; the only differences are the
capability profile and two gates. Call sites **[M]**:

| Stage | Call | deepinfra | fireworks | local | claude |
|---|---|---|---|---|---|
| init | `AgentDB(...)` then `init_agentdb(db)` then **`db.lifecycle.run_sweep()`** | `core/agentdb.py:38-70` | ✔ | ✔ | ✔ |
| profile | `capabilities=` | `SERVERLESS_CAPABILITIES` (`deepinfra.py:1731`) | `SERVERLESS_CAPABILITIES` (`fireworks.py:1132`) | `LOCAL_CAPABILITIES` (`local.py:1119`) | `CLAUDE_CAPABILITIES` (`claude.py:185`) |
| per turn | `prepare_turn_async()` | `:2162` | `:1397` | `:1405` | `:434` |
| per turn | `finalize_turn_async()` | `:2119` | `:1358` | `:1364` | `:414` |
| per turn | `report_directories()` / `record_turn_context()` | `:2211` / `:2213` | `:1440` / `:1442` | `:1448` / `:1450` | **not called** |
| session close | `end_session(jsonl_path, run_consolidation=llm_fn is not None)` | `:1790` | `:1181` | `:1168` | `:240` |

Capability profiles (`agentdb/adapters/capabilities.py`) **[M]**:

- `SERVERLESS_CAPABILITIES` (DeepInfra, Fireworks): `inject_workspace=True`,
  `inject_work_context=**False**`, `max_injection_tokens=2048`.
- `LOCAL_CAPABILITIES`: `inject_workspace=True`, `inject_work_context=True`, `max_injection_tokens=4096`.
- `CLAUDE_CAPABILITIES`: `inject_workspace=**False**`, `inject_work_context=**False**`,
  `max_injection_tokens=**0**`.

**Effective retrieval configuration** — `budget_optimized` (`agentdb/core/profiles.py:89-101`), nothing overridden **[M]**:

```
retrieve_limit 5 · min_composite_score 0.0
ranker_weights: provenance .35 · recency .25 · confidence .25 · causal .15 · semantic 0.0 · workspace 0.0
injection: context_token_limit 1000 · memory_budget_chars 2000 · line "- {key}: {value}"
capture:   conversation_jsonl false · auto_persist_response false · track_directories false
lifecycle: confidence_decay 0.0 · archival_threshold 0.10 · staleness_days 90 · reinforce_rate 0.10
```

`ranker_weights.workspace` and `.semantic` being **0.0** is what makes the
workspace-scoped and embedding work inert at ranking time even though
`embeddings.enabled: true` **[M]** (`profiles.py:95`, 26 vectors present).

### 1.2 What `prepare_turn_async()` composes — and what survives to the model

`prepare_turn_async` (`agentdb/adapters/middleware.py:523-567`) builds messages in this order:
system prompt → `retrieve()` → conflict override lines → `## Relevant memory for this turn`
→ `## Workspace` (if `inject_workspace`) → `## Current work context` (if `inject_work_context`) → user query.

AgentGate then does **not** pass those messages to the provider. It extracts the
blocks and re-composes them through its own scope table (`runners/deepinfra.py:2166-2170`,
`core/injection.py:478-536`). The net effect per runner:

| AgentDB block | deepinfra / fireworks | local | claude |
|---|---|---|---|
| `## Relevant memory for this turn` | rendered as AgentGate's `## Relevant memory for this turn` (`EVERY_TURN`) | same | retrieved, **then dropped** (`max_injection_tokens=0` ⇒ no workspace/work, and recall is not re-rendered) |
| `## Workspace` | produced by AgentDB, **discarded** by AgentGate — no `workspace` asset is ever added in `build_turn_injections` | **discarded** | n/a |
| `## Current work context` | never produced (`inject_work_context=False`) | **discarded** | n/a |
| `memory/compaction/checkpoint/…` lines | **dropped** by `split_memory_parts` (`MemoryAsset.CHECKPOINT` → `NEVER`) | same | same |

**[M]** `core/injection.py` `ASSET_SCOPES`: `"workspace": SESSION_BOUNDARY`,
`"work_context": EVERY_TURN`, but **`build_turn_injections` adds neither** — no
producer call site exists (`grep 'asset="workspace"' → 0`). The four blocks
AgentGate can actually emit are `orientation`, `repo_map`, `managed_guidance`,
`memory_records`, `compaction_summary`, `skills_nudge`.

So on the dominant runner (DeepInfra) the AgentDB contribution to a prompt is
**exactly one block, containing only `memory_records` lines**, and every line in
that block is a compaction checkpoint, which §1.3 shows is always filtered out.

### 1.3 The two gates that decide whether recall happens at all

**[M]** `runners/deepinfra.py:2158`:

```python
if self._agentdb_middleware is not None and self._guidance_filtered is True:
    ... prepare_turn_async(...)
```

and `:2008` inside `_managed_guidance_text`: `if self._guidance_filtered is not True: return ""`.

`_guidance_filtered` is `exclusion_is_active(middleware)` (`core/context/recall_exclusion.py:73-88`),
which requires all of `EXCLUDED_RECALL_PREFIXES` — **including `memory/guidance/`** — to be
installed. `agentdatabase 0.10.0` supports `exclude_key_prefixes` **[M]**
(`middleware.py:100`), so the gate is *open* today. It becomes closed on any downgrade
below 0.10.0, and both the recall path and managed guidance silently switch off together.

`local.py:1379` has **no** such gate: it calls `prepare_turn_async` unconditionally,
so the local runner is the only one that will recall even when the exclusion is absent.
That asymmetry is undocumented.

### 1.4 `record_turn_context()` and `report_directories()` — what is stored, and its quality

Both are **in-memory only** (`middleware.py:642-701`: `_session_work_log`, `_session_dir_state`;
capped at 20 turns / 200 dirs). They are **never persisted** to SQLite; the only durable trace is
whatever `write_session_summary()` copies into `session_summary.jsonl` at `end_session`.

The values come from regex over the **model's response text** (`runners/deepinfra.py:112-118`):

```python
def _extract_files(text): return _re.findall(r"(?:[\w./-]+/[\w.-]+\.\w{1,6}|/[\w./-]+\.\w{1,6})", text)
files_written=[]
key_fact=(response_text[:120].split(".")[0] if response_text else "")
```

Consequences, all **[M]** in the archive:

- **`files_written` is hard-coded `[]` in all three calling runners**
  (`grep files_written → deepinfra.py:2217, fireworks.py:1446, local.py:1454`). The
  "wrote X" half of the work log can never be populated.
- **`files_read` is every path-like token**, not what was read. In
  `session_summary.jsonl` this yields entries like `//github.com.` and
  `//github.com/jorgemario503/agentgate/pull/`.
- **`key_fact` is the first 120 chars of the reply at a sentence boundary** — usually
  "I'll confirm the merge…" prose, not a fact. Measured: in the 1795282796 summary line
  for 2026-11-22, 5 of 5 `last_work_context` turns read "I'll confirm the merge…".
- **`report_directories` is fed the same regex output**, which is why `temp_dirs`
  contains fragments like `/spec/`, `/orchestration/`, `/.../`, `//pypi.org/project/…`.
  Measured across 66 summary lines / 383 `temp_dirs` entries: **326 (85.1%) are
  path fragments or URL segments, not directories** **[M]**.

**Agent-visible cost.** The model sees these lists and spends reasoning on them **[M]**:
- `1795379948.682439` t11: *"(The \"Session directories\" and checkpoints in memory are parsed path-fragment noise — ignoring; working against `/Users/…`)"*
- `1795379948.682439` t10: *"The \"Repository map: agentgate\" and the long \"Session directories\" list are noise (wrong repo / parsed path fragments) — I'm working in **Komper**… Ignoring them."*

This is the clearest measured case of AgentDB-adjacent state costing the model
attention and being explicitly discarded.

### 1.5 `finalize_turn_async()` and outcome labels

`finalize_turn` (`middleware.py:248-375`) writes: explicit `memory_writes` (AgentGate passes
**none**), auto-persisted response (`false`), conversation JSONL (`false`), directory
snapshots (only when `track_directories`, default off), then `record_outcome`.

**Outcome vocabulary is not what the store shows** **[M]**:

- Code emits `task_complete` / `task_cancelled` / `task_failed`
  (`deepinfra.py:2203, 2226, 2230, 2233`).
- The store contains **only** `task_complete` (1063) and `task_failed` (90).
  **Zero `task_cancelled` rows.** `sqlite3 … group by outcome_type` ⇒ 2 values.
- **[R]** AgentGate's code and the store therefore disagree: cancelled turns are either
  never flushed before process exit, or the store predates the `task_cancelled` label.
  This is not resolvable from the data alone — flagged in §7.

**Labels are turn-scoped, not task-scoped** **[M]**: DeepInfra calls
`_record_outcome(response_text, "task_complete", 1.0)` after **every** successful LLM call,
including each of the up-to-25 tool-iteration round-trips inside one user turn
(`max_tool_iterations` default 25, `providers.py:299`). 803 of 1153 outcomes belong to
`slack_assistant`; per-session splitting is not possible (§2.4).

### 1.6 Session tracking, JSONL ingestion, sweeps, consolidation, managed guidance

| Mechanism | State | Evidence |
|---|---|---|
| `end_session` → `write_session_summary` | **active** | 17 `session_summary.jsonl` files, 66 lines **[M]** |
| JSONL **ingestion** (`ingest.py`, `ingest_turns`) | **not used** | no call site in `core/`, `runners/`, `bots/` **[M]** |
| `working_dirs` reported to AgentDB | **not passed** | all four runners call `end_session(thread_id, jsonl_path, …)` with **no `working_dirs=`** (`deepinfra.py:1790`, `fireworks.py:1181`, `local.py:1168`, `claude.py:240`) ⇒ summary falls back to `prepare_turn` memory **[M]** |
| Lifecycle sweep | **runs once at startup, is a near-no-op** | `core/agentdb.py:70` `db.lifecycle.run_sweep()`; decay 0.0, staleness 90 d, only `agent_inferred` rows **[M]** |
| Consolidation synthesis | **off** | `AGENTDB_CONSOLIDATION_ENABLED` unset ⇒ `build_consolidation_llm_fn` returns `None` ⇒ `run_consolidation=False` **[M]** |
| Consolidation copy path | **never reached** | `consolidation_state`: `slack_assistant session_count=1`, `agent session_count=1`; never hits `min_sessions=10` **[M]** |
| Managed guidance | **installed, never resolves** | `select_unique` present (0.10.0), `_guidance_filtered` True, but `managed_guidance_selections()` is empty and DeepInfra declines to resolve scope (see code comment `_managed_guidance_text` "This runtime cannot") **[M]** |
| Recall exclusions | **active** | `memory/guidance/` + `memory/compaction/summary/` exactly excluded (`recall_exclusion.py:28-33`) **[M]** |
| `write()` / `retrieve_by_entities()` from AgentGate | **never called** | no call site outside agentdb's own package **[M]** |

**What this means:** on the shipped configuration the AgentDB pipeline executes
`retrieve → rank → pack → (drop)`, `record_outcome`, and a JSONL summary line. Every
other mechanism — capture, JSONL ingestion, synthesis, decay, reinforcement,
workspace ranking, semantic ranking, managed guidance delivery — is installed but
produces nothing in the store.

### 1.7 The one AgentDB failure mode that is visible in data

**[M]** `audit_log`: 101 `permission_denied`, concentrated in November:

| Month | Agents denied |
|---|---|
| 2026-07 | komper 9, surfer 18 |
| 2026-08 | whatsapp 6 |
| 2026-11 | agentdev 24, maven 20, slack 14, komper 7, telegram 3 |

Payload (`audit_log`): `"reason": "Agent 'telegram_assistant_komper' has no explicit write
permission for 'memory/episodic/claude/telegram_assistant_komper/…' and default_policy is 'deny'"` **[M]**.

**[R]** These are `directory_tracking` writes (§3) rejected because the agent scope in force
at the time did not cover that key. Today `permissions.yaml` grants the whole
`memory/episodic/` prefix via `default_agent_scope`, so the same call would succeed — the
denials are history, not a live bug. They are nonetheless the **only** governance signal this
deployment has ever produced, and it is 101 lines of internal noise, not a policy decision.

---

## 2. Dataset coverage

### 2.1 What exists on disk

Measured by walking `agent-sessions/` **[M]**:

| Asset | Count | Size | Notes |
|---|---|---|---|
| Execution archive (`*/deepinfra_history/*.json`, `*/fireworks_history/*.json`) | **35 files** | **51.6 MB** | the authoritative transcript; 33 685 messages across the 28 Slack/Telegram histories |
| — median / max file | — | 1.24 MB / 4.68 MB | `1795282796.617009.json` is the largest |
| `_artifacts/` (compressed tool-result originals) | **2 399 files** | **4.62 MB** | Slack only; 14 session-hash dirs |
| `session_summary.jsonl` | 17 files, 66 lines | ~90 KB | AgentDB's only durable session output |
| `audit.log` (AgentGate-side) | 1 per session | up to 195 KB | tool-call decisions, not memory |
| AgentDB `agentdb.sqlite` | 26 `memories`, 247 `conflicts`, 1 153 `outcomes`, 3 265 `audit_log`, 0 `external_retrieves` | 4.85 MB (41% freelist) | **[M]** |
| AgentDB `embeddings.db` | 26 vectors (`all-MiniLM-L6-v2`, 384-d), 0 `session_topics` | 459 KB | one vector per live memory **[M]** |

### 2.2 Provider / runner / agent spread

| Runner | Sessions with an archive | Archive files |
|---|---|---|
| DeepInfra (`SERVERLESS_CAPABILITIES`) | Slack 27, Telegram 4 agents (`assistant`, `agentdev`, `maven`, `komper`) | 32 |
| Fireworks (`SERVERLESS_CAPABILITIES`) | Telegram 3 agents (`assistant`, `surfer`, `komper`), WhatsApp 1 | 6 |
| Local / Claude | **no archives present** | 0 |

Outcome rows by agent **[M]**: `slack_assistant` 803 (93.9% success) ·
`telegram_assistant` 277 (87.4%) · `telegram_assistant_maven` 34 (94.1%) ·
`telegram_assistant_surfer` 25 (84.0%) · `telegram_assistant_komper` 14 (100%).

Short vs long **[M]**: user-turn counts run from **1** (`slack/1795320185.870799` is 53 messages)
to **138** (`slack/1795282796.617009`, 4 291 messages). Both extremes are DeepInfra/Slack.

### 2.3 Duration and sparsity of the AgentDB dataset

**[M]** `audit_log` spans `2026-07-11 → 2026-12-06`; `outcomes` spans the same. But:

```
memory_retrieve   2026-07 402 | 2026-08 6 | 2026-09 6 | 2026-11 694 | 2026-12 220
memory_outcome    2026-07 376 | 2026-09 6 |             2026-11 591 | 2026-12 180
memory_write      2026-07 437 | 2026-09 6 |             2026-11 230
```

So the store is **five months wide and three weeks deep**: three disjoint bursts
(Jul 11–31, a 6-event blip in Sep, Nov 21 – Dec 6) separated by **~3.5 months of no data**.
**Only 38 distinct sessions** ever performed a retrieval, and 33 produced an outcome.

### 2.4 What cannot be measured

| Question | Why unavailable | Class |
|---|---|---|
| Which outcome belongs to which user turn | `outcomes` has `session_id` but no `message_id`/turn; `linked_retrieval_sequence` is **NULL for 100% of 1 153 rows** | **[U]** |
| Whether a retrieved memory changed the response | no per-record citation, no counterfactual run, no per-turn outcome link | **[U]** |
| Per-request injection size as actually sent | the ephemeral context is never logged; archives store the *unprojected* messages, and the request-side projection is computed per call and discarded | **[U]** |
| Recall hits that were *rendered* | `audit_log.memory_retrieve` records `record_ids` that were **candidates**, before AgentGate's scope filter drops checkpoints (§1.2). The two counts disagree — see §3.2 | **[U]** |
| Latency / cost of retrieval | nothing times `prepare_turn` | **[U]** |

Provider `finish_reason` is also not persisted in the archive **[M]**: history messages carry
only `{role, content, tool_calls, tool_call_id}`, so a truncation can only be inferred from
runner-side messages, never from the stored transcript (§9.3).

---

## 3. Quantitative findings

### 3.1 Assets stored vs written

**[M]** 673 `memory_write` audit events, but **26 rows** in `memories` ⇒ **96% of writes no
longer exist**. Breakdown of the 673 written keys (from `audit_log.payload.key`):

| Family | Writes | Live rows | Verdict |
|---|---|---|---|
| `memory/episodic/claude/<agent>/<sid>/directory_tracking/…` | most of 673 | 4 | write-only "operational breadcrumb", never read (§3.2) |
| `memory/compaction/checkpoint/<sid>` | remainder | 22 | `{"session_id": …, "type": "checkpoint"}` — **57 bytes each** |
| anything else (`memory/working`, `org`, `long_term`, `canonical`) | **0** | **0** | nothing in production writes a fact |

Total live content: **17 342 bytes** across all 26 keys (17 230 of it the 4 directory
snapshots; 1 254 bytes of checkpoints). The store contains **no memory of any kind other than
session bookkeeping**. All 26 live rows are `origin=agent_inferred`, `kind=source`,
`archived=0`, `confidence=1.0`, `version=1`, `agent_id=slack_assistant`.

**Duplicates [M]:** the same `memory/compaction/checkpoint/<sid>` key is rewritten on **every**
session close — e.g. `1795282796.617009` has **11** live rows for one key, `1795379948.682439`
has 3, `1795282705.156629` has 2. `store.write()` appends; it does not upsert by key. So
"one session's tombstone" becomes N indistinguishable rows that all survive into retrieval.

### 3.2 Retrieval: frequency, and the gap between "retrieved" and "injected"

**Retrieval volume [M]:** 1 328 `memory_retrieve` calls over 38 sessions. Distribution of
returned `record_ids` cardinality:

| records returned | calls | share |
|---|---|---|
| **0** | **451** | **34.0%** |
| 1–4 | 158 | 11.9% |
| 5 | 647 | 48.7% |
| 27 (Jul-only, pre-fix) | 63 | 4.7% |
| 7–11 | 9 | 0.7% |

**Rate [M]:** 1 328 retrievals over 33 685 archived messages ≈ 4.5 retrievals per turn: one
`retrieve()` per model round-trip, including each tool-iteration call inside a turn. With
`retrieve_limit=5` against a 26-row store, a retrieval almost always returns something —
and, per the table below, almost always the same thing.

**Which records actually were returned [M]** (join `audit_log.payload.record_ids` → `memories`):

| Record | Key | Returned | `retrieval_count` |
|---|---|---|---|
| `9e54b240…` | `memory/compaction/checkpoint/1795282705.156629` | **480** | 479 |
| `56c829fd…` | `.../checkpoint/1795311336.921829` | **459** | 458 |
| `30fbce28…` | `.../checkpoint/1795320185.870799` | **453** | 452 |
| `1bd5ccf9…` | `.../checkpoint/1795282796.617009` | **453** | 452 |
| `dfee1d10…` | `.../checkpoint/1795282796.617009` | **377** | 376 |
| `32cbdfad…` | `.../directory_tracking/…` | 107 | 107 |
| `92577055…` | `.../directory_tracking/…` | 5 | 5 |

**Every retrieval that returned anything returned only bookkeeping.** The five checkpoint rows —
all `{"type":"checkpoint"}` stubs — account for **2 222 of ~2 800 returned ids (79%)**; the
remaining 21% are directory snapshots. **Zero substantive memory was ever retrieved**, because
none exists (§3.1).

**The rendering gap [R]:** of every one of those hits, AgentGate drops checkpoints
(`MemoryAsset.CHECKPOINT → InjectionScope.NEVER`) and AgentDB itself drops directory snapshots
(`_INJECTION_EXCLUDED_KEY_PATTERNS = ("/directory_tracking/",)`, `middleware.py:727`).
**[R] Therefore the number of records that actually reached a model prompt through
`## Relevant memory for this turn` in the entire dataset is: zero.**

**Cross-session reuse [R]:** the only cross-session hits ever produced were checkpoints, and a
checkpoint carries a `session_id` and nothing else, so "reuse" transferred no information. There
is **no measured instance of a memory from session A influencing session B.**

**Repeated injection overhead [R], bounded from data:** 480 identical checkpoint hits over the
same session, each one passed through `split_memory_parts()` and dropped. That is 480 cycles of
audit write + JSON payload + scope classification producing nothing. Audit volume attributable
to these no-ops: `memory_retrieve` payloads total **1.34 MB** of the audit log (§3.5), of which
the 79% checkpoint share is ~1.06 MB.

### 3.3 Ranking, reinforcement, decay, consolidation — what the numbers say

**Ranking [M]:** `signal_scores` recorded in `audit_log` are near-identical within a call —
e.g. `0.825, 0.825, 0.825, 0.825, 0.825, 0.620854, 0.620795, …` for a 27-hit retrieval. With
`semantic = workspace = 0.0` and every record sharing `origin=agent_inferred`,
`confidence=1.0`, `entities=[]`, the only differentiating signal left is **recency**, and
the store's rows are near-identical in age and content. The ranking stack therefore
distinguishes nothing that matters here.

**Reinforcement [M]:** `retrieval_count` on the checkpoint rows (**479, 458, 452, 452, 376**)
tracks retrieved-hits minus one exactly. `reinforce()` (`lifecycle_manager.py:360-371`) also
does `min(1.0, confidence + 0.10)` — on `confidence = 1.0` that is a **no-op**, so the
confidence half of reinforcement has never had an observable effect on any row in this store.

**Decay [M]:** `confidence_decay_rate = 0.0` in `budget_optimized` ⇒ step 1 and step 2 of
`run_sweep()` cannot archive anything. Staleness (90 days) has not yet elapsed for any Nov row.
Live rows: `archived = 0` for all 26. **The lifecycle sweep has archived zero records since
2026-07** despite running at every process start.

**Consolidation [M]:** `consolidation_state` holds two rows, both `session_count = 1`, with
`last_run_at` never advancing past the first close. `min_sessions = 10` was never reached on a
consecutive-run basis, and `run_consolidation` is `False` because synthesis is off
(§1.6). **Consolidation has never run.**

**Conflicts [M]:** 247 rows, **0 resolved**, **0 auto-resolved**, and `conflicts` is a
*table*, never read by any runner for injection — `pending_conflicts()` is exposed
(`core/agentdb.py:AgentDBSurface`) but no runner surfaces it. Composition:

| Pair family | Count | What it actually is |
|---|---|---|
| checkpoint ↔ checkpoint | **241** | two `{"type":"checkpoint"}` stubs marked semantically conflicting |
| directory_tracking ↔ directory_tracking | 6 | two path snapshots differing by a few files |
| anything substantive | **0** | — |

**97.6% of the governance layer's conflict output is a false positive between two empty
tombstones.** `conflict_type='semantic'` is being emitted for 237 of them, i.e. the embedding
conflict detector fires on short, templated JSON values that carry no meaning at all.

### 3.4 Accuracy of file read/write metadata and outcome labels

| Field | Claimed | Measured reality | Class |
|---|---|---|---|
| `files_written` | written files per turn | **always `[]`** — hard-coded in 3 runners | **[M]** |
| `files_read` | files read per turn | every path-like token in the *reply*, incl. `//github.com.` | **[M]** |
| `key_fact` | a fact | first ≤120 chars of the reply | **[M]** |
| `temp_dirs` | directories touched | **85.1%** are path fragments (326/383) | **[M]** |
| `turn_count` in summary | turns this session | `len(_session_work_log)` capped at 20 ⇒ saturates at 20 while the session ran 138 user turns | **[M]** (`1795282796`: 6 summaries all `turn_count` 20/9/20/17/19/4) |
| `task_complete` / `task_failed` | task outcome | per **model call**, not per user task; `task_cancelled` never appears | **[M]/[R]** |
| `working_dirs` | dirs for the session | falls back to `prepare_turn` memory because no caller passes them (§1.6) | **[M]** |
| `repository_id` | derived at write time | present only in newer summary lines (`2026-12-04`+), `komper` | **[M]** |

**Net:** of the six fields AgentDB persists about a turn, four are mechanically wrong or
degenerate, one is a truncation, and one (`turn_count`) saturates.

### 3.5 JSONL vs SQLite: duplication and volume

**Duplication [M].** The same session close writes the same information to two places:

1. `session_summary.jsonl` (append-only file, one line per close)
2. `memories` row `memory/compaction/checkpoint/<sid>` (57 B) — **and every prior line stays**

Measured on session `1795282796.617009`: **6 summary lines** in
`agent-sessions/slack/1795282796.617009/workspace/session_summary.jsonl` (9 331 B) against
**11** live checkpoint rows for that one key. Both carry `session_id`; the JSONL line is a
strict superset of the checkpoint. The checkpoint is the *only* thing retrieval can return,
and it is the *least* informative copy of that data.

**Volume [M]** in `audit_log` (the largest AgentDB table):

| Event | Rows | Bytes | Bytes/row |
|---|---|---|---|
| `memory_retrieve` | 1 328 | 1 342 907 | **1 011** |
| `memory_outcome` | 1 153 | 359 070 | 311 |
| `memory_write` | 673 | 151 896 | 226 |
| `permission_denied` | 101 | 36 948 | 366 |
| `conflict_detected` | 10 | 2 820 | 282 |

The `memory_retrieve` row stores the **full user query** — the three largest payloads are
13 225 / 11 904 / 11 226 chars, i.e. entire specification documents pasted as a prompt. So
the audit table is a **second copy of user prompt text**, at ~1 KB per retrieval, retained
forever (no retention policy exists: `grep 'DELETE FROM audit_log' → 0`).

### 3.6 Useful agent reflections lost through truncation

**Available [U] for the recall path:** nothing was ever recalled, so no reflection was ever
truncated *by AgentDB's* `_MAX_EPISODIC_VALUE_CHARS = 2000` or `memory_budget_chars = 2000`.

**[M] for the work-context/JSONL path** — reflections *were* recorded and *were* cut:
`key_fact = response_text[:120].split(".")[0]` truncates at the first period. Measured
examples that lost their content in `last_work_context`:

- `"Turn 25: read … I'll record the acceptance, then lay out the decisions"` — the decision list is gone.
- `"Turn 3: read core/agentdb.py, … I'll check the AgentDB memory injection behavior…"` — the finding is gone.

In `1795379948.682439` a real, valuable reflection *did* survive — because the model wrote it
into its reply and it happened to fit before a period:

> `Turn 11: read … (The "Session directories" and checkpoints in memory are parsed path-fragment noise — ignoring; working against /Users/…)`

That sentence is the single most useful piece of agent self-knowledge in the dataset, and it
survived only by accident: it is inside the first 120 characters of that reply. Anything the
model concluded at character 121+ was dropped. **54.3% of `last_work_context` turn
entries measured (133 of 245) begin with "I'll …" / "Let me …" intent rather than a
conclusion** **[M]** — the truncation systematically keeps the plan and discards the result.

---

## 4. Representative examples (redacted)

Each entry names the **session / turn / asset** it came from so it can be re-inspected.
Personal paths are abbreviated to `~/`.

### 4.1 Useful memory — the one thing AgentDB captured that mattered

> **Source:** `agent-sessions/slack/1795379948.682439/workspace/session_summary.jsonl`, line
> `2026-11-24T03:33:24`, `last_work_context` turn 11.
> **Asset:** checkpoint `memory/compaction/checkpoint/1795379948.682439` (value is only the stub).

```
Turn 11: read docs/spec/ADR-retailer-handoff.md, api/v1/retailer_handoff.py.
(The "Session directories" and checkpoints in memory are parsed path-fragment noise — ignoring;
working against ~/…/komper)
```

**Why it is useful:** it is a working conclusion ("the injected directory list is noise, the real
repo is X") that a resuming agent needs. **Why it is fragile:** it survived the 120-char cut by a
few characters; the same conclusion stated one clause later would have been lost (§3.6).

### 4.2 Redundant memory — 11 copies of one tombstone

> **Source:** `agentdb.sqlite › memories`, key `memory/compaction/checkpoint/1795282796.617009`.
> 11 live rows, each `{"session_id": "1795282796.617009", "type": "checkpoint"}` (57 B),
> ids `1bd5ccf9…, dfee1d10…, db7d06cb…, ca69f958…, 46644927…, c8755e21…, …`.
> **Retrieved:** 453 times (§3.2).

**Why it is redundant:** the record is a tombstone with no content, written once per session
close and never deduplicated. Eleven rows say the same nothing. It is AgentGate that finally
discards them (`core/injection.py` `memory_asset_of → CHECKPOINT → NEVER`), after AgentDB has
stored, ranked, scored, returned and audited each of them 453 times.

### 4.3 Irrelevant / incorrect memory — directory "snapshots" of nothing

> **Source:** `agentdb.sqlite › memories`, key
> `memory/episodic/claude/slack_assistant/1795282705.156629/directory_tracking/20261121T234539782850-0000`
> (3 667 B). Value: `{"directory_snapshot": {"directory": "agent-sessions", "file_count": 52,
> "entries": [{"path": "agent-sessions/.DS_Store", …}, {"path": "agent-sessions/slack/…/audit.log"}, …]}}`

**Why it is incorrect as "memory":** it is a listing of the archive directory itself, containing
its own audit logs and `.DS_Store`. AgentDB classifies it as `origin=agent_inferred`,
`confidence=1.0` — indistinguishable in the store from a real inferred fact — while both
AgentDB (`_INJECTION_EXCLUDED_KEY_PATTERNS`) and AgentGate filter it out of injection. It
exists only to be excluded, 107 times.

> **Source:** `agent-sessions/slack/1795379948.682439/workspace/session_summary.jsonl`,
> `2026-11-25T03:32:37`, `temp_dirs[0..4]`:
> `["/.../", "/…/", "/spec/", "/branch/", "/cookie/account/branch/", "/restart/", "/storage/", …]`

**Why it is incorrect:** these are not directories. They are path fragments the regex in
`_extract_files`/`report_directories` lifted out of prose. 85.1% of all `temp_dirs` are like this (§3.4).

### 4.4 Memory injected at an inappropriate time

> **Source:** `agent-sessions/slack/deepinfra_history/1795379948.682439.json`, assistant message
> `idx 1208` (turn 10, session working in a **different repository**):
> *"The \"Repository map: agentgate\" and the long \"Session directories\" list are noise (wrong
> repo / parsed path fragments) — I'm working in **Komper** at `~/…/komper`. Ignoring them."*

**What was injected:** AgentGate's repo map (a boundary asset, one repo — `agentgate`) plus
AgentDB's session-directory list, into a session whose work had moved to another repository.
**What it cost:** one assistant turn was spent identifying and discarding injected context.
This is a cross-repo scoping failure: `workspace_id`/`repository_id` exist as columns in
`memories` and as tie-break inputs in `retrieve(scope=…)`, but AgentGate **never passes
`scope=`** (`grep 'scope=' runners/ → 0`) and `ranker_weights.workspace = 0.0`, so scope can
neither filter nor rank.

### 4.5 Valuable execution lessons missing from memory

> **Source:** `agent-sessions/telegram/deepinfra_history/7173262513.json`, tool messages
> `idx 21` (`/bin/sh: timeout: command not found`), `idx 439` (`sh: vitest: command not found`),
> `idx 457` (`sed: <file>.md: No such file or directory` — a typo'd filename, redacted), `idx 486`
> (`ERR_PNPM_RECURSIVE_RUN_FIRST_FAIL`), `idx 498` (Playwright `toBeVisible() failed`).

Measured two ways, because the threshold changes the answer **[M]**: **617 of 16 614 (3.7%)**
tool results carry a *strict* failure marker (`command not found`, `No such file`, `[exit 1]`,
`traceback`); **1 738 of 19 198 (9.1%)** match a *loose* pattern that also counts the word
`error` anywhere — and the loose count is inflated by successful commands that merely *print*
"error" (a probed HTTP 404, a grep hit). The strict figure is the defensible one.

**None of these 617 reached memory.** `finalize_turn` looks only at `model_response`
(`auto_persist_response` is off, and AgentGate passes `memory_writes=None`), so the tool result —
the only place a failure is stated — is never a memory candidate. The durable trace of these
failures is the execution archive; AgentDB cannot see it (§5, §7).

### 4.6 Opportunities to improve tool selection (observable, unrecorded)

**Tool-call distribution across 19 075 calls [M]:**

| Tool | Calls | Share |
|---|---|---|
| `Bash` | 15 750 | **82.6%** |
| `Edit` | 1 982 | 10.4% |
| `Read` | 616 | 3.2% |
| `Write` | 604 | 3.2% |
| `lookup_directory` | 41 | 0.2% |
| `Glob` `33`, `remember_directory` `20`, `Grep` `15`, `skill_read` `13`, `tool_result_read` `1` | 82 | 0.4% |

The system prompt instructs "call `lookup_directory` first … If not found, locate it yourself,
then call `remember_directory`". Measured compliance: **20 `remember_directory` calls against
41 `lookup_directory` calls**, and `Grep`/`Glob` ≈ 0.25% of traffic while `Bash` is 82.6%.
That is a concrete, measurable skill/tool-selection gap — and it is *exactly* the kind of
lesson memory should carry ("in this workspace, prefer `Read`/`Grep` over `Bash cat`; the
directory registry is not being maintained"). **Nothing in the store records it**, because
no component writes tool statistics into AgentDB.

### 4.7 Experiences that could support failure recovery

> **Source:** `agent-sessions/slack/deepinfra_history/1796504720.145049.json`, tool messages
> `idx 557` and `idx 631` — the CLM failure-index self-tests:
> `"=== FALSE NEGATIVE: a real failure whose text carries no marker === records: 0 -> a real
> no_match failure is INVISIBLE to failure_index …"`

This is a model *discovering a defect in its own failure-detection tool* and stating the lesson
plainly. The lesson lives in the transcript and in a checkpoint stub. A future session working on
`failure_index` would have to re-read 1 096 messages to find it. This is the strongest case in
the dataset for **memory over archive**: the archive has the text; it has no way to surface it.

---

## 5. Simplification evaluation

The question is not "is AgentDB well built" but "which of its mechanisms has this deployment
ever been able to use, and what would break if it were removed". Each item below is scored
against measured evidence.

### 5.1 Parent execution records vs per-operation assets

**Evidence [M]:** every tool result already lives in the execution archive
(`deepinfra_history/*.json`, 35 files / 51.6 MB) and, when bulky, in `_artifacts/`
(2 399 files / 4.62 MB, content-addressed with a `_dedup_index.json`). AgentDB independently
records *derived, lossy* fragments of the same activity: `directory_tracking` snapshots
(3 667 B each, 4 rows, 107 retrievals) and `key_fact` truncations.

**Judgement.** The parent record is strictly better: complete, ordered, replayable, already
deduplicated by content hash. The per-operation assets add **no information the parent lacks**
and lose the parts that matter (§4.5, §3.6). The 2 399-artifact store proves AgentGate can
address one operation among thousands without AgentDB's help
(`tool_result_read('<sha256>', start, limit)`).

**Recommendation — remove per-operation episodic assets** (`directory_tracking`, per-turn
`key_fact`). Keep *pointers* into the parent record instead (§5.5).

### 5.2 Reusing existing execution archives

**Evidence [M]:** archives are per-session JSON arrays; `_artifacts/` is already an indexed
blob store; `failure_index` (`core/context/projection.py`) is an existing, tested, bounded
*index over* the archive with stable references — and the model itself validated it in
session `1796504720` (§4.7).

**Judgement.** AgentDB's consolidation is a **second, weaker archive index**: it sees only
`model_response` (never tool results), never merges across sessions in practice (§3.3), and
stores the result as opaque text. Re-using the archive as the substrate means memory becomes
*a curated view over records that already exist*, not a parallel copy of them.

**Recommendation — make the archive the system of record; AgentDB owns selection and
presentation only.** This is the single biggest simplification available.

### 5.3 JSONL vs SQLite responsibilities

**Evidence [M]:** one session close writes the same facts twice — a `session_summary.jsonl`
line (superset: `working_dirs`, `repository_id`, `temp_dirs`, `turn_count`, `last_work_context`)
and a `memories` checkpoint row (57-byte stub). The JSONL has **17 files / 66 lines** and is
*never read back* by any code path (`grep 'session_summary.jsonl'` shows writes only). The
SQLite copy is the only one retrievable, and it is the one with no content.

**Judgement.** The split is backwards. The richer artifact is write-only; the retrievable
artifact is empty.

**Recommendation:** one durable artifact per session close, in the format that will be *read*.
If retrieval needs it, put it where retrieval reads; if it is for humans/resume, do not also
copy it into the memory store. Do not maintain both.

### 5.4 Passive observation hooks

**Evidence [M]:** `record_turn_context` and `report_directories` are pure in-memory calls whose
inputs are regex over the assistant's prose. Four of six persisted fields are wrong or
degenerate (§3.4). They exist to serve `## Current work context`, a block that **no runner
injects** (§1.2 — `SERVERLESS` disables it; AgentGate discards it for `LOCAL`).

**Judgement.** These hooks observe *the wrong surface*. The facts worth remembering — which
tool failed, which file changed, which command was retried — are in the tool stream, which the
hooks never see.

**Recommendation — make observation explicit and tool-aware, or remove it.** A hook that
guesses from prose is worse than none: it produced 85% noise that the model then spent turns
discounting (§4.4).

### 5.5 Metadata and relationship discovery

**Evidence [M]:** schema columns exist for the interesting relations —
`canonical_fingerprint` (unique index for derived canonicals), `source_record_ids`,
`repository_id`, `workspace_id`, `task_type`, `environment`, `entities`, `conflict_id`,
`session_id`. Measured state: **0 derived canonicals, 0 populated `source_record_ids`,
`entities` empty on all 26 rows, `conflict_id` null everywhere**, and the only populated
relation is `conflict_id`'s table (247 rows, 97.6% between two empty stubs).

**Judgement.** The relationship layer is fully specified and entirely unexercised. It is
complexity paid for and not used — but it is also *cheap* (columns, not processes) and it is
the part that would matter if memory were ever curated.

**Recommendation — keep the schema, delete nothing, but do not build on it until one
relationship type has produced a decision.** The one relation worth building first is
`canonical → source_ids` (a lesson pointing at the archive records that justify it), because
that is the pointer type §5.1/§5.2 need.

### 5.6 Every-turn versus selective injection

**Evidence [M]:** `memory_records` is `EVERY_TURN` (`core/injection.py:105`) and
`prepare_turn_async` runs once per **model call** — 1 328 retrievals over 33 685 messages, ~4.5
per turn (§3.2). 34% of those returned nothing. Of those that returned something, **100% was
filtered out before the prompt** (§3.2, [R]). Managed guidance is also `EVERY_TURN` but never
resolves (§1.6).

**Judgement.** Every-turn retrieval currently costs a synchronous local query + audit row
(mean payload 1 011 B) per model round-trip and delivers zero bytes to the model. The
*mechanism* (per-turn recall) is not wrong; the *population* is empty, so the schedule has
never been tested against real content.

**Recommendation — keep per-turn recall as a capability, but make "nothing to inject" a
first-class, cheap, unlogged fast path.** A retrieval that returns only excluded records should
not write an audit row, increment `retrieval_count`, or require scope classification. Also
introduce **selective** injection as the default for the session-boundary assets, which
already are selective and already work (`orientation`, `repo_map`).

### 5.7 Do lifecycle and ranking justify their complexity?

| Mechanism | Configured | Ever fired with effect | Evidence |
|---|---|---|---|
| Confidence decay | 0.0 | **no** | `archived=0` for all rows **[M]** |
| Archival below threshold | 0.10 | **no** (nothing decays) | same |
| Staleness archival | 90 d | **no** | no row is 90 d stale **[M]** |
| Reinforcement (count) | 0.10 | yes, but only on rows that are then discarded | `retrieval_count` 479 **[M]** |
| Reinforcement (confidence) | 0.10 | **no-op at confidence 1.0** | `min(1.0, 1.0+0.1)` **[M]** |
| Semantic ranking | weight 0.0 | **no** | `profiles.py:95` **[M]** |
| Workspace ranking | weight 0.0 | **no** | same |
| Provenance/recency/confidence/causal | .35/.25/.25/.15 | **ran, distinguished nothing** | near-identical `signal_scores` **[M]** |
| Conflict detection | on | fired 247×, **0 resolved**, 97.6% false positive | §3.3 **[M]** |
| Consolidation | off | **never ran** | §3.3 **[M]** |

**Verdict [R]:** the ranking and lifecycle stack is **correctly built and totally unexercised**.
It is not *wrong*; it is *unfalsified*. Six of ten mechanisms have never once changed an outcome
in this deployment. The cost of leaving them on is small (a sweep at startup, a 6-term weighted
sum); the cost of leaving them on **and believing they work** is high, because the earlier
assessment cited them as active capabilities.

**Recommendation — cut the *default* configuration to the three signals that could ever
distinguish records here (provenance, recency, confidence), delete decay from the default
profile, and require an explicit opt-in for semantic/workspace ranking together with evidence
that it changed a ranking.** Keep the code; stop shipping the illusion.

### 5.8 AgentDB responsibilities vs AgentGate responsibilities

**Measured overlap [M]:**

| Capability | Implemented in **both** | Which one is live |
|---|---|---|
| Scope classification of records | `memory_asset_of` (AgentGate) vs `kind`/prefix filters (AgentDB) | AgentGate's wins; AgentDB's `kind` is `source` for every row |
| Injection exclusion | `exclude_key_prefixes` (AgentDB, 0.10.0) vs `split_memory_parts` + `ASSET_SCOPES` (AgentGate) | both run, redundant |
| Session summary persistence | `write_session_summary` (AgentDB) vs `session_summary.jsonl` read by AgentGate | JSONL written, never read |
| Work context rendering | `_build_work_context_block` (AgentDB) vs `build_turn_injections` (AgentGate) | AgentGate's; AgentDB's discarded |
| Workspace block | `_build_workspace_block` (AgentDB, 50 lines incl. `git` subprocesses) | **discarded by every runner** |
| Failure detection | `failure_index` (AgentGate, structured) vs free-text conflict detection (AgentDB) | AgentGate's only |
| Directory tracking | `report_directories` (AgentDB) vs `extract_existing_dirs` (AgentGate) | both, disagreeing |

**When a capability is implemented on both sides, the AgentDB side is the one discarded.**
That is the cleanest statement of the boundary problem: AgentDB is currently producing
several assets whose only consumer is AgentGate's *discard* logic.

**Recommended boundary.** AgentDB = **store + selection + governance of durable, cross-session
knowledge** (what is true, since when, on whose authority, and what may be recalled). AgentGate
= **per-turn context assembly, scoping, formatting, and all observation of its own execution**
(tools, files, failures, archives). Everything in the bottom half of the table above belongs to
AgentGate because it is derived from AgentGate's own runtime.

---

## 6. Prioritized recommendations for the final AgentDB specification

Ordered by expected value per unit of change. Each is a decision the spec must take, not an
implementation ticket.

### P0 — decide before anything else

1. **Define what a memory is, and let nothing else be one.** Today `memories` contains
   tombstones and directory listings and no knowledge (§3.1). The spec must state the record
   families AgentDB is allowed to store, and forbid `type: checkpoint` and
   `directory_tracking` from being stored as *memories* at all. Session bookkeeping belongs in
   a session log, not in the retrieval index.
2. **Make the execution archive the system of record (AgentGate), and memory a curated view
   over it.** A memory record must reference its evidence (`source_record_ids` →
   archive message / artifact sha256). This is the one change that makes every later
   feature verifiable: a recalled lesson can be traced back to the tool result that taught it.
3. **Retire every mechanism that has never changed an outcome** unless the spec can name the
   observable it would change: decay, staleness archival, `internal` archival threshold,
   confidence reinforcement, semantic ranking, workspace ranking, conflict detection on
   tombstones, auto-consolidation. Keep the code behind an explicit experimental flag; do not
   ship them as active configuration.

### P1 — correctness of what is kept

4. **One write per key.** `write()` appends; a session close produces 11 rows for one key
   (§4.2). Pick upsert-by-key or a unique index, or state that duplicates are expected and the
   reader must `select_unique()` (0.9.0 already added the reader half).
5. **Fix the observation surface.** `files_written=[]` hard-coded and `files_read` = every
   path token (§3.4) must not survive into the spec. Either observe the tool stream
   (AgentGate's job) or remove the fields. Never regex the assistant's prose into structured
   data.
6. **Structured outcome vocabulary, linked to a turn.** `task_complete` per model call with
   `linked_retrieval_sequence = NULL` on 100% of rows (§3.4) cannot support any evaluation of
   memory value. The spec must require (a) task-level, not call-level, outcomes, and (b) a
   link to the retrieval that preceded them — otherwise no future assessment can be better than
   this one.
7. **Audit retention.** `audit_log` stores full user prompts (3 payloads > 11 KB) with no
   retention policy (§3.5). Decide: keep hashes/ids, not query text, or bound retention.

### P2 — the features that would pay off (in order)

8. **Failure memory, sourced from tool results.** 617 tool results in the archive carry a
   strict failure marker and **none reached memory** (§4.5). This is the highest-value memory
   type and it is currently unimplemented. It pairs with the existing `failure_index`
   (AgentGate) rather than duplicating it.
9. **Tool/skill selection memory.** Measured: `Bash` 82.6% of calls, `Grep` 0.25%, and the
   instructed `lookup_directory`→`remember_directory` pairing runs 41→20 (§4.6). A memory that
   says "prefer Read/Grep in this workspace" is grounded, measurable, and absent.
10. **Selective, scoped recall.** `scope=` is never passed and `workspace` weight is 0.0 (§4.4),
    so a Komper session is shown an agentgate repo map. Scope must be a hard filter for
    repository-bound assets, and the spec should say which assets are session/resume/boundary
    scoped (AgentGate already models this correctly in `ASSET_SCOPES` — adopt it).

### P3 — simplify the interface

11. **One injection surface.** AgentDB composes `## Workspace`, `## Current work context` and
    `## Relevant memory`; every runner discards all but the last (§1.2, 50 lines of
    `_build_workspace_block` incl. `git` subprocesses never used). Either AgentDB returns
    *records* and the host formats, or AgentDB formats and the host injects verbatim. Not both.
12. **Make the "nothing to recall" path free** — no audit row, no count increment, no scope
    classification (§5.6). 451 of 1 328 retrievals returned nothing and still cost a row.
13. **Delete or delegate `record_turn_context` / `report_directories`** (§5.4). Their product
    is 85% noise and they are the source of the two instances where the model had to say
    "ignoring this" (§4.4).

---

## 7. Limitations of this assessment

1. **The memory population is empty, so nothing about *retrieval quality* could be measured.**
   Zero substantive records exist (§3.1). Every ranking/consolidation/conflict statement is a
   statement about *configuration and unused capability*, not about the quality of AgentDB's
   algorithms on real knowledge. Any claim in the earlier 0.7.0 assessment that a ranking
   signal "works" is untested here and should be read as unverified.
2. **"Zero records reached a prompt" is [R], not [M].** It follows from two code filters
   (`MemoryAsset.CHECKPOINT → NEVER`; `_INJECTION_EXCLUDED_KEY_PATTERNS`) plus the population
   being 100% checkpoints/directories. There is no telemetry of the composed ephemeral context,
   so it cannot be confirmed by log inspection — only by re-running `build_turn_injections` on
   the recorded retrieval payloads in an isolated process.
3. **`outcomes` cannot be attributed to turns** (`linked_retrieval_sequence` NULL on 1 153/1 153
   rows), so no before/after comparison of "injected vs not injected" is possible.
4. **The dataset is three bursts, not a time series** (§2.3). Jul 11–31, Sep 6 events, Nov 21 –
   Dec 6. Growth, decay and consolidation behaviour over months cannot be measured.
5. **`task_cancelled` is emitted by code but absent from the store** (§1.5). Either the store
   predates the label or cancelled turns are not flushed. Not resolvable read-only; the
   outcome distribution in §2.2/§3.4 may therefore under-count cancelled work.
6. **Two failure-marker thresholds disagree by 2.5×** (3.7% strict vs 9.1% loose, §4.5); the
   loose one counts successful commands that print "error". The strict count is used.
7. **`_artifacts/` exists only for Slack** (2 399 files), so archive/artifact comparisons
   (§5.1) are Slack-only; Telegram sessions hold bulky tool results inline.
8. **File size is not content size.** `agentdb.sqlite` is 4.85 MB of which 41% is freelist
   (§0); quoting 4.85 MB as "memory retained" would be wrong by ~2 MB.
9. **This assessment was itself run inside an AgentGate/AgentDB session**
   (`1796523014.266939`). Its own retrievals are part of the 1 328 counted, and its prompt is
   the largest `memory_retrieve` payload class described in §3.5. It is a participant, not a
   neutral observer — but it was read-only, and no lifecycle/consolidation/reinforcement call
   was made against the live store.

---

## 8. What changed since the 0.7.0 assessment (2026-11-21)

The earlier document (`docs/spec/assessment/agentdb-runtime-assessment.md`) is superseded.
Material differences found now:

| Claim in 0.7.0 assessment | Now | Why |
|---|---|---|
| "4 memories, all `directory_tracking`" | 26 memories: 4 directories + 22 checkpoints | newer traffic |
| "conflicts table populated" | 247 rows, **0 resolved, 97.6% checkpoint↔checkpoint** | conflict detection is producing noise, not governance |
| "`end_session` writes `memory/compaction/checkpoint`" | true, and it is the **only** retrievable record family, and AgentGate discards it | the interaction between the two layers was not examined |
| "retrieval active, near-empty" | corrected: **nothing was ever injected**; 34% of retrievals returned 0, the rest returned only stubs | measured with `record_ids` cardinality + join to `memories` |
| "agentdb 0.7.0" | **0.10.0** — `select_unique` and `exclude_key_prefixes` now exist and are wired | package upgraded |
| "lifecycle sweep effectively no-op" | still true; now quantified: **archived = 0 rows since Jul** | measured |
| "auto-consolidation copy-only gap" | still true, and **also never triggered** (`session_count = 1`, `min_sessions = 10`) | measured |
| not covered | the **`files_written=[]` / regex-derived metadata** defect (§3.4) | new finding |
| not covered | **`_guidance_filtered` gate turns off recall *and* guidance together** (§1.3) | new finding |
| not covered | **`workspace`/`work_context` blocks are never injected by any runner** (§1.2) | new finding |

---

## 9. Answer to the operational question raised mid-assessment

> "Report the effective model output limit, provider `finish_reason`, and whether the previous
> failure occurred during tool-call generation or final response generation."

### 9.1 Effective model output limit

**[M]** `DEEPINFRA_MAX_TOKENS` is **empty** in `.env`. The runner does not leave `max_tokens`
unset: `_effective_output_limit()` (`runners/deepinfra.py:667-678`) falls back to
`DEFAULT_RESERVED_OUTPUT = 4_096` (`core/context/budget.py:36`) and sends it explicitly
(`:834-836`: *"Send the SAME effective output limit the budget reserved"*).

**Effective output limit = 4 096 tokens per provider call**, reserved out of the context budget
and requested explicitly. Fireworks would be 4 096 too (`providers.py:161`); the value is not
increased by anything in this assessment.

### 9.2 Provider `finish_reason` — not persisted

**[M]** The execution archive stores only `{role, content, tool_calls, tool_call_id}` — no
`finish_reason`, no `usage`. The runner *does* inspect it (`runners/deepinfra.py:1316` →
`completion_error(choice.get("finish_reason"), …)`), but only to convert `"length"` into the
message *"The model reached its output limit before completing the reply."*
(`runners/open_model_response.py:72-73`) and then returns; the reason code is discarded, and the
`ResultMessage` is not written into the transcript.

**Available substitutes [M]:**
- Sessions containing that message: `1796395828` (16 occurrences), `1796493524` (30),
  `1796504720` (1), `1795619941` (1), `1795209855` (1).
- All 16 in `1796395828` occur in **`role: "user"`** messages (the pasted CLM briefs, e.g.
  idx 382, 802, 1577) — i.e. text that *mentions* an output limit, **not** a provider event.
- **The session that failed (`1796523014.266939`) contains no such message**, and its last
  assistant message is 148 characters with a valid `tool_calls` array.

### 9.3 Where the failure occurred

**Answer: during the transition after tool-call generation, not during final-response
generation.** Evidence **[M]**:

- Archive `1796523014.266939.json`: **212 messages, 86 assistant messages, all 86 carrying
  `tool_calls`**, maximum assistant content length **150** characters, no message with content
  > 20 000 chars. Last assistant message is prose + a tool call:
  *"I have enough evidence. Let me verify two last data points (… ) and then write the assessment."*
- A `finish_reason == "length"` truncation would have produced the truncation message and
  `is_error=True` before any tool dispatch (§1.5 / `:1316-1322`). That did not happen.
- Therefore the last **completed** provider exchange emitted a **tool call successfully**. The
  failure is on the far side of it: the tool result was never recorded, and the next model call
  never produced an assistant message. There is **no log of the failing provider response**, so
  the *cause* (context-budget refusal, transport error, or process interruption) is **[U]**.

**Corroborating pattern [M]:** assistant content in this session is uniformly short
(≤150 chars) and always followed by a tool call — 86/86. The evidence shows the failure is at a
**tool-call boundary**, not an output-length boundary; and since `finish_reason` is not
persisted, a future occurrence would be equally undiagnosable. That is itself a finding: **the
runner discards the one field needed to distinguish "limit hit" from "transport failed"**
(recommendation P1-6/P1-7).

---

## 10. Bottom line

**Where AgentDB provides real value today: nowhere in the recall path.** Over 1 328 retrievals
across 38 sessions and five months, the store has never contained a record that could reach a
model prompt. The value it does provide is real but small and entirely **AgentGate-side in
origin**: a per-turn hook that records an outcome and a session summary, which is then used to
drive continuation (`session_summary.jsonl`) — and even that is 85% regex noise with a
hard-coded `files_written=[]`.

**Where it could provide value, from the same data:** failure memory (617 strict failure
results, none recorded), tool/skill-selection memory (82.6% `Bash`, 0.25% `Grep`, measured
against a prompt that asks for the opposite), and scope-correct recall (a Komper session
currently receives an agentgate repo map and has to say so — §4.4). All three require AgentDB
to consume **AgentGate's execution records**, which already exist, are complete, and are
already content-addressed.

**What that implies for the specification:** AgentDB's durable responsibility is
*selection and governance of cross-session knowledge with provenance*; AgentGate's is
*observation of its own execution and assembly of this turn's context*. The current build
inverts this — AgentDB guesses at observation (`record_turn_context`, `report_directories`,
`directory_tracking`) and AgentGate re-implements selection (`ASSET_SCOPES`,
`split_memory_parts`, `memory_asset_of`). Every measured defect in this report is a symptom of
that inversion.

### Coverage ledger

| Area | Status |
|---|---|
| Implementation / call sites | covered (§1, 4 runners, exact line refs) |
| Effective configuration | covered (§0, §1.1) |
| Store population & growth | covered (§3.1, §3.5) |
| Retrieval frequency / reuse / injection | covered (§3.2); injection = 0 [R] |
| Ranking / reinforcement / decay / consolidation | covered (§3.3) |
| Metadata & outcome accuracy | covered (§3.4) |
| Archive / artifact / JSONL sizes & duplication | covered (§2.1, §3.5) |
| Cross-provider coverage | DeepInfra + Fireworks measured; Local/Claude **no archives** (§2.2) [U] |
| Actual injected bytes per request | **unavailable** (§2.4) [U] |
| Provider `finish_reason` history | **unavailable** — not persisted (§9.2) [U] |
| Per-turn outcome attribution | **unavailable** — no link column populated (§3.4) [U] |

---

# Part II — Version cohorts and execution opportunities

*Added 2026-12-06. Part I above is preserved verbatim as the aggregate view; where Part II
disagrees with Part I, Part II is the corrected reading and says so explicitly.*

## 11. Deployment timeline

### 11.1 Evidence used

Three independent clocks, cross-checked:

1. **Git** — AgentGate commits (`git log --date=short`) and agentdatabase tags.
2. **Session-id timestamps** — a Slack session id is `chat.postMessage` unix time, so
   `datetime.fromtimestamp(float(id))` dates the session's first message **[M]**.
3. **`audit_log.created_at`** — the first and last AgentDB event per `session_id` **[M]**.

Provider/model configuration is **not** recoverable per session **[U]**: archives record no
model id, and `providers.py` defaults are all applied at process start. Fireworks is identifiable
only by archive directory (`fireworks_history`).

### 11.2 AgentGate feature commits that change memory behaviour

| Date | Commit | Change that matters here |
|---|---|---|
| 2026-11-17 | `2424416` | DeepInfra runner added. Memory composed as `"## Relevant memory for this turn\n" + "\n\n".join(non-prompt prepare_turn messages)` — **everything `prepare_turn_async` returned, verbatim, with no asset classification** |
| 2026-11-19 | `a6eb3c4`, `95098e3` | prompt files become the source of truth; session states / resume injection |
| 2026-11-20 | `3544fdc` | AgentDB enabled by default, hard-fail on misconfig |
| 2026-11-20 | `597a82e` | drop skill/proposal surface removed in agentdb 0.5.0 |
| **2026-11-21** | **`5ca265e`** | **`tracking_directories=["agent-sessions"]` removed from `AgentDB(...)`** — after this no new `directory_tracking` rows are written |
| 2026-11-21 | `1038fab`…`2cde16b` | consolidation `llm_fn` wiring, flag-gated and **off by default** |
| 2026-11-24 | `fb9e299` | "only report directories that exist" (`extract_existing_dirs`) |
| 2026-11-24 | `ac8dc32` | repo map rooted on evidence, injected once per session |
| **2026-11-25** | **`afb4030`** | **`core/injection.py` created**; memory no longer passed verbatim. `ASSET_SCOPES` introduced. **Checkpoint filtering does NOT yet exist** (`grep MemoryAsset.CHECKPOINT` at `afb4030` → **0**) |
| **2026-11-25** | **`2777452`** | **`MemoryAsset.CHECKPOINT` + `split_memory_parts` introduced. This is the commit that first stops checkpoints from being injected** |
| 2026-11-27/28 | `99432d9`, `5db40de`, `b81b005` | managed guidance; exact key prefixes |
| **2026-11-29** | `9d4c873`, **`c6ef281`** | use `exclude_key_prefixes`; **skip AgentDB recall entirely when exclusion is unconfirmed** (the `_guidance_filtered` gate) |
| 2026-12-01 | `6baf4a5`, `6dc3f4f`, `b4d3fe6` | compaction-summary exclusion on every recall-injecting runner |
| **2026-12-04** | `1723bc8`…`e0e90e1` | **CLM M1** — bounded inference context over an append-only archive; projection, stubs, consolidated checkpoint digest |
| 2026-12-05 | `4e4fa6e`…`4d0e916` | **CLM M2** — tool schema enforcement, structured execution status, stopped batches, per-turn retry budget |

### 11.3 agentdatabase releases (installed line, chronological)

| Version | Tag commit | Date | Relevant to memory behaviour |
|---|---|---|---|
| 0.5.x | — | before 2026-11-20 | `tracking_directories` collects snapshots **by default** |
| **0.6.0** | `0cc34a0` / `f608665` | 2026-11-20 | applicability-aware retrieval, identity fields, temporal gate |
| **0.7.0** | `411bc8b` / `4bae2f7` | **2026-11-21** | `build_llm_fn`; `working_dirs` on checkpoint/summary (spec §7); **`directory_tracking` becomes opt-in** (`2f1de52`); `default_agent_scope` (`d3a18fa`); configurable consolidation thresholds |
| **0.8.0** | `79bcfdf` / `6d6a803` | **2026-11-25** | **`f4f5b27` removes the compaction checkpoint record** |
| **0.9.0** | `8f3133b` | 2026-11-26 | `select_unique()`; `repository_id` derived at write time |
| **0.10.0** | `4faba34` | **2026-11-29** | `exclude_key_prefixes` exact-prefix exclusion (#23) |
| — (unreleased HEAD) | `9e35279` | 2026-12-05 | neutral asset API `db.assets` |

### 11.4 The crucial coupling

**AgentGate and agentdatabase change in lock-step, and the checkpoint filter depends on both
moving.** The store's 22 live `memory/compaction/checkpoint/` rows can only have been written by
agentdatabase **≤ 0.7.0** (0.8.0 deleted the record type). AgentGate's checkpoint *filter* only
exists from `2777452` (2026-11-25). Between 2026-11-21 and 2026-11-25 those rows were written
**and still injected**, because `afb4030` had not yet added the filter — and before `afb4030`
they were injected by construction.

**This directly corrects Part I §3.2.** Part I concluded "records actually reaching a prompt:
zero", derived from the *current* filters. That conclusion is only valid for the current
cohort. For sessions before `2777452` the same rows **were** rendered into
`## Relevant memory for this turn`. Part I's statement is retained above for comparison; the
corrected per-cohort statement is §13.

### 11.5 Session → era association

Assigned from **runtime evidence only**: the session id timestamp, the session's
`audit_log` window, and content markers in the recorded system prompt. Markers measured
across all 35 archives:

| Marker in recorded system prompt | Era it implies |
|---|---|
| *(no system message at all)* | pre-prompt-file era, ≤ 2026-11-18 |
| `### Most recent turns` present | ≥ `d984db5` (2026-11-19) resume injection |
| `## Your starting directory` / `## Repository map` | ≥ 2026-11-24 (`ef5ac4a`, `ac8dc32`) |
| `## Repository guidance for this task` | ≥ 2026-11-27 (`99432d9`) |
| prompt tail `[…truncated]` | CLM M1 projection (`1723bc8`, 2026-12-04) |

Measured marker matrix **[M]** (35 archives):

| Marker | Count |
|---|---|
| has system prompt with "Base instructions" | 30 of 35 |
| `### Most recent turns` | 14 |
| `Available skills` | 13 |
| `## Your starting directory` | **0** |
| `## Repository map` | **0** |
| `## Repository guidance for this task` | **0** |
| prompt tail `[…truncated]` (CLM projection) | 4 |

**Uncertainty, stated explicitly.** `## Your starting directory` and `## Repository map` appear
in **zero** recorded prompts even though those commits shipped on 2026-11-24, before eight of
the sessions. Two readings are consistent with the data and this assessment cannot separate them:

- **[R-a]** boundary assets are only in `ephemeral_context`, which the archive does not store,
  so their absence from the system prompt is expected and they did fire; or
- **[R-a′]** they did not fire on those sessions.

Because this cannot be settled read-only, **marker absence is treated as "no evidence", never
as "feature absent"**.

**Era assignment [M id + audit window, R for commit]:**

| Era | Definition | Sessions |
|---|---|---|
| **E0 — pre-prompt** | ≤ 2026-11-18; no recorded system prompt | `1795097949.842919` (11-19 08:19, no system msg) ★ |
| **E1 — verbatim memory** | 11-19 → 11-24; memory passed through unfiltered; agentdb ≤ 0.7.0; `tracking_directories` on until 11-21 | `1795111030`, `1795193407`, `1795198471`, `1795209855`, `1795213454`, `1795225223`, `1795277824`, `1795278103`, `1795282705`, `1795282796`, `1795287953`, `1795311336`, `1795320185`, `1795379948`, `1795466469`, `1795475371`, `1795533217`, `1795564103`, `1795616867`, `1795619941`, `1795645597`, + telegram `7173262513` (all agents), whatsapp `50376958084` |
| **E2 — scoped, unfiltered** | 11-25 → 11-28; `afb4030` scoping, **no** checkpoint filter yet | sessions whose audit window spans 11-25…11-28: `1795533217` (→11-29), `1795616867` (→12-05), `1795619941` (→12-05), `1795645597` (→12-04) |
| **E3 — scoped + filtered** | ≥ 11-29; checkpoint filter (`2777452`) + recall gate (`c6ef281`) active | `1796150511`, `1796319673`, `1796395828`, `1796493524`, `1796504720`, `1796523014` |
| **E4 — CLM** | ≥ 12-04; E3 + archive projection | `1796395828` (from 12-04 14:50), `1796493524`, `1796504720`, `1796523014` |

★ `1795097949` has no system message but its id dates 11-19 08:19; it is **ambiguous E0/E1** and
is excluded from cohort rates.

**Reused session ids [M]** — three sessions span eras, so era is assigned **per audit window,
not per session**:

| Session | Audit window | Eras touched |
|---|---|---|
| `1795282796.617009` | 2026-11-21 17:55 → **2026-12-05 21:17** | E1 → E3 |
| `1795379948.682439` | 2026-11-22 20:39 → **2026-12-05 18:02** | E1 → E3 |
| `1795533217.948099` | 2026-11-24 15:17 → **2026-11-29 06:53** | E1 → E3 |
| `1795616867`, `1795619941`, `1795645597` | 11-25 → 12-04/05 | E1/E2 → E3 |

`7173262513` (Telegram) is the worst case: **one id shared by five agents**
(`telegram_assistant`, `agentdev`, `maven`, `komper`, and the fireworks `surfer`), audit window
**2026-07-12 → 2026-11-21**, 430 retrievals. Its `session_id` cannot identify a session, an
agent, or an era **[M]**. It is excluded from cohort denominators.

---

## 12. Recalculated findings by cohort

### 12.1 The denominator problem

Two problems make naive per-era rates wrong, and both must be stated before any number:

1. **Outcome rows cannot be dated.** `outcomes` has no `created_at` usable per era and
   `audit_log.memory_outcome` is the only dated copy. Of 1 153 outcomes, **566 fall before
   2026-11-25** and 587 after. Per-era outcome rates are therefore keyed on the journal, not
   the table.
2. **Session ids are reused across eras** (§11.5): `1795282796`, `1795379948`, `1795533217`,
   `1795616867`, `1795619941`, `1795645597` each span 10–14 days and multiple commits. Grouping
   by session id alone would label 12 "E1" sessions as current.

### 12.2 Model round-trips per model call — a measured structural constant

**[R]** Starting with CLM (`1723bc8`, 2026-12-04) the runner sends **exactly one completion
per model call, with `max_tokens: 4096` always set** (`runners/deepinfra.py:838-842`;
`_effective_output_limit()` never returns `None`). Before CLM the same `kwargs` block already
built `max_tokens` from `_effective_output_limit()`, so the shape is unchanged. A turn of *k*
tool iterations therefore produces *k+1* model calls and **k+1 `prepare_turn` calls**.

Measured **[M]**: 1 328 retrievals / 33 685 archived messages ≈ **1 retrieval per 25 messages**,
i.e. one per model call, not one per user turn. Part I §3.2's "≈4.5 per turn" stands; the
correct unit is **per inference**.

### 12.3 Tool-call reconstruction (deterministic, from archives)

Reconstructed from `tool_calls` arrays only — no text parsing **[M]**:

| Cohort | Sessions | Tool calls | Assistant msgs | Calls/assistant msg | Max calls in one message |
|---|---|---|---|---|---|
| **E1** (≤11-24) | 21 slack + 4 telegram | 9 216 | 5 035 | **1.83** | 4 |
| **E3/E4** (≥11-29) | 6 slack | 3 994 | 2 216 | **1.80** | 3 |
| All | 35 | **19 075** | 10 539 | 1.81 | 4 |

**Conclusion:** the DeepInfra model has *never* emitted parallel tool calls at scale; assistant
messages carry 1.8 calls on average and never more than 4. Parallelism is therefore **not** a
lever here, and the "one tool per round-trip" cost model is accurate for every era.

**Assistant reply length [M]:** max 150 characters in the current session
(`1796523014`, 86/86 messages with a tool call), max 25 020 chars across all archives
(`1795533217`, one long prose reply). Tool-calling turns stay far below `max_tokens = 4096`;
no era shows evidence of length-driven truncation.

### 12.4 Retrieval by era (journal-keyed)

**[M]** grouped by each session's **first** retrieval, to avoid a session that straddles eras
being counted in the newer one:

| Era | Sessions | Retrievals | Returned 0 | Empty rate |
|---|---|---|---|---|
| E0 (pre-prompt, Jul/Aug) | 8 | 485 | 178 | **36.7%** |
| E1 (11-19 → 11-24) | 18 | 560 | 207 | **37.0%** |
| E2 (11-25 → 11-28) | 5 | 162 | 39 | 24.1% |
| E3 (11-29 → 12-03) | 2 | 63 | 14 | 22.2% |
| E4 (CLM, ≥12-04) | 5 | 58 | 13 | 22.4% |

**Reading:** the empty-return rate **improved 15 points** between E1 and E3/E4. It did not
improve because retrieval got better — the store shrank (§12.5). The *relative* ordering is
stable across both grouping rules (§11.5); the **absolute** numbers are not, because grouping by
last retrieval moves 509 of 1 328 retrievals into E4. **Only the direction is safe to cite.**

### 12.5 Memory writes by era — and the defect that was fixed

**[M]** `memory_write` events by day:

| Day | Writes | What was being written |
|---|---|---|
| Jul 11–31 | 437 | `directory_tracking`, reset-free, plus milestones |
| Sep 14 | 6 | residue |
| Nov 19–21 | 208 | **`directory_tracking` still on**; 88 on the 21st |
| **Nov 22–25** | **22** | **collapse — `5ca265e` removed `tracking_directories` on 11-21** |
| Nov 26 → Dec 6 | **0** | **nothing has been written since 2026-11-25** |

**Two findings, both new relative to Part I:**

- **The `directory_tracking` defect is fixed** (`5ca265e`, 2026-11-21). 85% of the live
  `memories` rows and the 6 `dirs↔dirs` conflicts date from before it. **Part I §5.4's
  recommendation to remove per-operation assets is already implemented**; what remains is the
  historical residue, which AgentDB never archives (decay 0.0).
- **Writes stopped entirely on 2026-11-25** — six days before the latest session, and it is
  *not* a regression: `f4f5b27` (agentdb 0.8.0, 2026-11-25) **deleted the compaction checkpoint
  record**, which was the only thing still being written. Since then **AgentDB has written
  nothing at all** in the E3/E4 era.

### 12.6 Injection behaviour by era — the correction to Part I

**[M] code + [R] application:**

| Era | How memory reached the prompt | Checkpoint rows reachable |
|---|---|---|
| E0 | `prepare_turn` messages appended to system prompt | **yes** |
| E1 (≤ 11-24) | `"## Relevant memory for this turn\n" + "\n\n".join(all non-prompt messages)` — **verbatim, no filter** (`2424416:1034-1046`) | **yes, rendered in full** |
| E2 (11-25 → 11-28) | `afb4030` scoping; `split_memory_parts` does **not** exist yet (`grep MemoryAsset.CHECKPOINT` = 0) | **yes** |
| E3/E4 (≥ 11-29) | `2777452` filter + `c6ef281` gate | **no — dropped before render** |

So Part I §3.2's "**zero records reached a prompt**" is correct **only for E3/E4**. In E0–E2 the
`{"type":"checkpoint"}` stubs and directory listings *were* injected. This is consistent with
the observed model behaviour: both instances of the model saying *"parsing path-fragment noise
— ignoring"* (`1795379948` t10, t11) are in **E1** sessions, on 2026-11-24 and 2026-11-25,
i.e. exactly the era when unfiltered records were rendered.

**Retrospective-filter prohibition, respected:** no E0–E2 session is credited or debited with
`2777452`'s behaviour in any table above.

### 12.7 Conflicts, lifecycle activity and metadata accuracy by cohort

| Metric | E1 (≤11-24) | E2 (11-25→28) | E3/E4 (≥11-29) | Source |
|---|---|---|---|---|
| Conflicts created | **77** (11-21→11-24) | **170** (11-25 only) | **0** after 11-25 | `conflicts.created_at` **[M]** |
| Conflicts resolved | 0 | 0 | 0 | **[M]** |
| Checkpoint↔checkpoint share | 100% of the 247 | 100% | n/a | **[M]** |
| `memory_write` events | 208 (11-19→21), 22 (11-22→25) | 0 | **0 (zero writes since 11-25)** | `audit_log` **[M]** |
| Lifecycle archived | 0 | 0 | 0 | all `memories.archived=0` **[M]** |
| Decayed | 0 | 0 | 0 | decay 0.0 **[M]** |
| Consolidation runs | 0 | 0 | 0 | `consolidation_state.session_count=1` **[M]** |
| Metadata accuracy (`files_written=[]`) | 100% wrong | 100% wrong | **100% wrong — still present** | `grep files_written` **[M]** |
| Metadata accuracy (`temp_dirs`) | 85% fragments | 85% fragments | **unchanged code path** | §3.4 **[M]** |

**The whole conflict population is a single-day artefact.** 170 of 247 conflicts were created on
2026-11-25 alone, from checkpoint stubs being rewritten many times in one day; when 0.8.0
removed the record type (`f4f5b27`, same day), conflict detection went to **0 and has stayed 0
for eleven days**. Conflict detection was never "on but noisy" — it was **noisy only while the
record type it mis-fires on existed**.

### 12.8 Which Part I defects survive in the latest deployment

| Part I defect | E3/E4 status | Evidence |
|---|---|---|
| §3.1 no substantive memory ever stored | **PRESENT** | 0 writes since 2026-11-25 **[M]** |
| §3.1 11 duplicate rows for one key | **RESOLVED by removal** | `f4f5b27` deleted the checkpoint record; no new duplicates **[M]** |
| §3.2 nothing reaches the prompt | **PRESENT and now by construction** | recall gate + filter mean nothing can reach it while the store is empty **[M]** |
| §3.3 97.6% false-positive conflicts | **GONE (no records to conflict)** | 0 conflicts since 11-25 **[M]** |
| §3.3 decay/archival/consolidation never fire | **PRESENT** | unchanged config **[M]** |
| §3.3 confidence reinforcement is a no-op at 1.0 | **PRESENT** | `middleware` unchanged **[M]** |
| §3.4 `files_written=[]` hard-coded | **PRESENT** | `grep files_written` → 3 runners **[M]** |
| §3.4 `files_read` = path tokens | **PRESENT** | same regex **[M]** |
| §3.4 `key_fact` = 120-char truncation | **PRESENT** | same code **[M]** |
| §3.4 `turn_count` saturates at 20 | **PRESENT** | `_session_work_log` cap **[M]** |
| §3.4 `task_cancelled` never stored | **PRESENT** | 0 rows **[M]** |
| §3.5 audit stores full prompts w/o retention | **PRESENT** | no purge code **[M]** |
| §5.4 directory_tracking noise | **FIXED** (`5ca265e`) | writes stop 11-22 **[M]** |
| §5.6 34% empty retrievals | **IMPROVED to 22%** | §12.4 **[M]** |
| §1.2 `workspace`/`work_context` blocks discarded | **PRESENT** | no producer in `build_turn_injections` **[M]** |
| §1.3 recall *and* guidance switch off together | **PRESENT** | `_guidance_filtered` gate **[M]** |

**Net: 13 of 16 survive. The two that were "fixed" were fixed by deleting the feature rather than
fixing it, and the third (empty-retrieval rate) improved only because the store emptied.**

---

## 13. Execution opportunities

### 13.1 Bash usage categorised by operation

Determined by matching the `command` argument of every `Bash` tool call against operation
rules — **not** by reading replies **[M]**. A call may match several operations (chain),
so shares do not sum to 100.

| Operation | Current (E3/E4) share of 3 025 Bash calls | Earlier (11 684) |
|---|---|---|
| `cat`/`head`/`tail` (file display) | **54.9%** | 56.0% |
| `echo` (mostly heredoc/progress noise) | 39.3% | 37.6% |
| `grep`/`rg` | **36.7%** | 33.6% |
| `sed`/`awk`/`cut`/`jq` | 20.6% | 20.0% |
| `git` (of which mutating: `add/commit/push/checkout/merge`) | 19.4% (**17.3% mutating**) | 20.6% |
| `find`/`ls`/`tree`/`du`/`wc` | 15.6% | 14.1% |
| test runners (`pytest`/`vitest`/`pnpm test`) | 14.4% | 17.4% |
| `python` (incl. `-c` one-liners) | 11.7% | 16.6% |
| package managers | 4.1% | 4.7% |
| filesystem mutation (`mkdir/cp/mv/rm/touch`) | 3.6% | 7.2% |
| `sqlite3` | 1.1% | 1.2% |
| network (`curl`/`wget`) | 0.8% | 0.9% |

**Chain depth [M]:** 884 of 3 025 (`29%`) current Bash calls contain exactly one `&&`/`;`/newline,
and 366 contain three. The tool is used as a *script*, not a command.

**The finding that matters for tool selection [M]:** the system prompt says

> *"Available tools: Bash (shell), Read, Write, Edit, Glob, Grep … **Prefer Read/Glob/Grep for
> inspection and Edit for surgical changes; use Bash for everything else.**"*

and yet **55% of Bash calls are file display** (`cat`/`head`/`tail`) against **100 `Read` calls
total** in the current cohort, and **37% are `grep`** against **2 `Grep` calls**. The instruction
asks for the opposite of what the model does, in every era. `Read` is 1 per 30 Bash calls;
`Grep` is 1 per 1 512. This is a measurable, repeated tool-selection failure that a capability-
selection memory could correct — and it is **the single largest execution cost in the dataset**.

### 13.2 Repeated failures and opportunities for better tool selection

Failures reconstructed by pairing each `role: "tool"` message with the tool-call id that
produced it **[M]** (far more reliable than Part I's text-only count):

| Cohort | Tool | Results | Failures | Failure rate |
|---|---|---|---|---|
| **Current** | Bash | 3 025 | 143 | **4.7%** |
| Current | Read | 100 | 7 | 7.0% |
| Current | Edit | 438 | 6 | **1.4%** |
| Earlier | Bash | 9 698 | 330 | 3.4% |
| Earlier | Read | 369 | 41 | **11.1%** |
| Earlier | Edit | 1 198 | 17 | 1.4% |

Failure modes in the current cohort **[M]**: `nonzero_exit` 67 · `python_traceback` 25 ·
`pkg_script_fail` 16 · `no_such_file` 12 · `command_not_found` 7 · Edit `old_string not found` 6
(+12 Bash-embedded). Earlier cohort adds `no_such_file` 45 and `command_not_found` 12.

**Two concrete, repeatable selection lessons present in the data and absent from memory:**

1. **`old_string not found` recurs across repos and eras** (`1796395828`:
   `core/context/model_limits…`, `runners/deepinfra.py`, `handoff/master-spec-to-…`;
   earlier `1795213454`: agentdb `test_adversarial…`). The fix is always "Read the file first" —
   a lesson no memory records.
2. **`Read` fails at 7–11%** because the model guesses paths (`Read` on a Python module that
   returned a docstring, not the file it wanted, in `1796504720`). `Glob` exists and is used
   **4 times in 19 075 tool calls**.

### 13.3 Reconstructed parent memory assets

18 assets reconstructed deterministically from the archives: each is what a *parent record*
would contain, with the evidence that justifies it. "Reconstructed from" names the exact
session/message/tool-call so every claim is checkable. Personal paths abbreviated.

| # | Kind | Reconstructed asset (condensed) | Reconstructed from | Value |
|---|---|---|---|---|
| A1 | **tool-selection lesson** | "In this workspace use `Read`/`Grep`/`Glob`, not `Bash cat`/`Bash grep`: 55% of Bash calls are file display, 100 `Read` vs 3 025 Bash" | all 35 archives; §13.1 counts | high |
| A2 | **tool-selection lesson** | "`Edit` fails with `old_string not found` unless the current file is read first — recurred in `core/context/…`, `runners/deepinfra.py`, `handoff/…`" | `1796395828` tool msgs after Edit calls; `1795213454` | high |
| A3 | **capability fact** | "`Glob` is effectively unused (4 calls / 19 075); path guesses cause 7–11% `Read` failure" | §13.1, §13.2 | high |
| A4 | **environment fact** | "`timeout` is not installed in the Telegram container; `/bin/sh` has no `timeout`" | `telegram/7173262513` tool msg 21 | medium |
| A5 | **test-tooling fact** | "`vitest` is not on PATH in this repo; use `pnpm --filter … test`" | `telegram/7173262513` tool msg 439 | medium |
| A6 | **build/CI lesson** | "`pnpm recursive run` aborts the whole pipeline on the first failing package; scope with `--filter`" | `telegram/7173262513` msg 486 | medium |
| A7 | **failure-detection lesson** | "`failure_index` misses real failures whose output has no marker; a `no_match` failure is invisible" | `1796504720` tool msgs 557, 631 | high |
| A8 | **harness defect** | "A `Write` with valid JSON but missing `content` writes a 0-byte file and reports success" | `1796395828` (model finding, verified in same session) | high |
| A9 | **architecture fact** | "`agentdb` is imported lazily inside `core/agentdb.py`, not at module import" | `1795282796` turn 16 (`last_work_context`) | low |
| A10 | **architecture fact** | "`## Relevant memory for this turn` is produced by the runner, not by the harness" | `telegram/7173262513` turn (resume summary) | medium |
| A11 | **process lesson** | "Injected 'Session directories' and checkpoints are path-fragment noise; the real repo is `~/…/komper`" | `1795379948` t10/t11 | high |
| A12 | **scope lesson** | "A Komper session is shown an `agentgate` repo map — repo evidence must be derived, not defaulted" | `1795379948` t10 | high |
| A13 | **docker/ops fact** | "Containers started with no env file and no mount fail all four preflight checks" | `1795645597` t2 | medium |
| A14 | **publishing fact** | "Published name is `agentgatedb`, not `agentgate`" | `1795282796` t7 | medium |
| A15 | **capability fact** | "Tools announce schema-incomplete calls that still execute (M2 pre-fix): `Write` without `content` = 0 bytes" | `1796395828` (M2 finding) | high |
| A16 | **retrieval lesson** | "`prepare_turn_async` returns workspace/work-context blocks that the host discards — do not pay for them" | §1.2 of this report | medium |
| A17 | **failure-recovery** | "Chained `&&` commands hide which step failed; 29% of Bash calls chain, median 3 steps" | §13.1 | medium |
| A18 | **env fact** | "`.venv` exists at repo root; `pip show agentdatabase` is the authoritative installed version" | `1795282705` audit log tool call | low |

### 13.4 What these assets demonstrate

Each row above exercises a mechanism the current build has no path to produce:

**Metadata filtering [R].** A1/A2/A3 carry `kind=tool_selection`, `repository_id=agentgate`,
`task_type=coding`, `evidence=[<artifact sha>, <session>:<msg>]`. A query for "how do I inspect
this repo" filters on `repository_id` + `kind` and returns A1/A3; a query about the datasurf-web
session must not receive A1. Today **no column can express this**: `entities` is empty on all
26 rows, `repository_id` is null on all but the newest summary lines, and `scope=` is never
passed by any runner (§4.4).

**Relationship discovery [R].** A7 and A8 both point at *the same defective component*
(`failure_index` / tool dispatch) from two sessions a day apart. A parent record with
`source_record_ids` would make that convergence visible; with `source_record_ids` empty on every
row (§5.5), the second observation is invisible to the first.

**Capability selection [R].** A1–A3 are exactly what a "which tool for which task" index needs:
observed frequency + observed failure rate per tool, per repository, with evidence. The data to
compute it exists in every archive; **nothing computes it**, because the observation hooks look
at the assistant's prose instead of the tool stream (§5.4).

**Failure recovery [R].** A2, A7, A17 are prescriptions a resuming agent can act on before it
repeats the failure. Present-day memory offers instead a 57-byte checkpoint stub (§4.2).

### 13.5 Parent records vs per-operation records — measured

| | Parent record (archive + artifact) | Per-operation record (AgentDB today) |
|---|---|---|
| Content of an `Edit` failure | full command, full error, exit code, order | `key_fact` = first 120 chars of the *reply* |
| Size per operation | ~0.4–4 KB (artifact p50 380 B, p90 4.5 KB) | 3 667 B for a directory listing, 57 B for a checkpoint |
| Retrievable by evidence | yes (`tool_result_read(<sha256>)`) | no (no pointer back) |
| Duplicated | dedup by content hash (2 399 files, 2 390 unique) | 11 rows for one key (§4.2) |
| Covers tool results | yes | **no — never observed** |
| Cross-session | only if queried | attempted, returned stubs |

**Per 1 000 tool calls, the archive stores ~400 KB of authoritative record; AgentDB stores
0 bytes of it.** The comparison is not close, and it is not a matter of tuning.

---

## 14. Current integration gaps — why reusable facts are still not written

Part I said "nothing in production writes a fact". That is true, but it conflates four different
causes. Separating them decides what to retain, simplify and remove.

### 14.1 The four causes, each traced to a commit

| # | Cause | Mechanism | Class | Evidence |
|---|---|---|---|---|
| **G1** | **No producer of knowledge was ever written** | No AgentGate code calls `db.write()`, `write_compaction_summary` is the only write path, and AgentDB's own capture (`auto_persist_response`, `conversation_jsonl`) is off in `budget_optimized` | **missing wiring** | `grep '\.db\.write(' → 0`; §1.6 **[M]** |
| **G2** | **The one durable write is structurally unreachable** | `write_compaction_summary` is called only from `on_compact`, which is invoked only from `_maybe_compact_history`; that function **returns immediately when a context budget is resolved** (`runners/deepinfra.py:706-707`), and a budget is **always** resolved for serverless runners (`runners/deepinfra.py:1922`, `client._budget = self._build_context_budget(...)`) | **current defect** | `memories` has **0** `memory/compaction/summary/` rows; the 3 audit hits for that prefix are *user queries*, not writes **[M]** |
| **G3** | **The recall path can only return bookkeeping** | Even if a summary were written, `recall_exclusion.py` excludes `memory/compaction/summary/` from generic recall by exact prefix (2026-12-01, `6dc3f4f`), so it can never reach a prompt | **deliberate configuration** | `EXCLUDED_RECALL_PREFIXES` **[M]** |
| **G4** | **What used to be written was bookkeeping, not knowledge** | `directory_tracking` (removed 2026-11-21, `5ca265e`) and the checkpoint tombstone (removed by agentdb 0.8.0, `f4f5b27`, 2026-11-25) | **historical defect, now removed** | 0 writes since 2026-11-25 23:13 **[M]** |

### 14.2 The consequence, stated precisely

**As of 2026-11-25 23:13 AgentDB receives no writes at all, and could not inject one if it did.**
Every one of the four write/capture paths is closed:

1. explicit `write()` — never called (G1)
2. auto-capture — `auto_persist_response: false` (G1)
3. compaction summary — unreachable (G2) **and** excluded from recall (G3)
4. directory/checkpoint — removed from both sides (G4)

This is not a regression introduced by this assessment; it is the cumulative result of four
separate correct-looking decisions (turn off noisy capture; delete the unused tombstone; exclude
session-scoped assets from cross-session recall; stop registering the directory tracker) that
together left **nothing**. It is also the clearest evidence for the boundary recommendation in
Part I §5.8: the writers that were removed were all *AgentGate-side observation*, and the
writer that remains is *inside a compaction path AgentGate no longer uses*.

### 14.3 Which gaps are historical, current, config-disabled or unwired

| Label | Gaps |
|---|---|
| **Historical defect (fixed)** | `directory_tracking` noise (`5ca265e`); checkpoint tombstones (`f4f5b27`); `files_written` never populated from directory capture |
| **Current defect (live, wrong)** | G2 unreachable summary write; `files_written=[]` hard-coded; `key_fact` 120-char truncation; `turn_count` cap 20; `task_cancelled` never persisted; `workspace`/`work_context` blocks built and discarded; `_guidance_filtered` coupling |
| **Disabled configuration (deliberate)** | `auto_persist_response: false`; `conversation_jsonl: false`; decay 0.0; `semantic`/`workspace` weights 0.0; `AGENTDB_CONSOLIDATION_ENABLED` unset; summary exclusion from recall |
| **Missing wiring (never built)** | No tool-stream observation; no `db.write()` producer; no `scope=` passed on retrieve; no `working_dirs=` passed to `end_session`; no consumer of `pending_conflicts()` in the prompt path (only `/conflicts` command, `core/commands.py:90`) |

---

## 15. Retain / simplify / remove matrix

Scored on **the latest implementation (E3/E4)** and on what AgentGate actually depends on.
"Dependency" = a live call site, not an intention.

| Capability | AgentGate dependency | Evidence it works | Verdict | Why |
|---|---|---|---|---|
| `prepare_turn_async` / `retrieve()` | 4 runners, every model call | returns rows, 22% empty | **RETAIN** | the one surface that is genuinely wired *and* cheap to keep |
| `finalize_turn_async` (outcome only) | 4 runners | 1 153 outcome rows, always paired | **RETAIN (narrow)** | keep outcome; drop the write/capture branches it also carries |
| `end_session` + session JSONL | 4 runners | 17 files / 66 lines, **never read back** | **SIMPLIFY** | still useful as a session record, but nothing consumes it; make it or delete it |
| `write_compaction_summary` | 3 runners, unreachable | 0 rows | **REMOVE or FIX** | G2: dead code path that looks alive |
| `report_directories` | 3 runners (claude none) | 85% fragments | **REMOVE** | inputs come from prose regex; upstream source already replaced by `dir_evidence` |
| `record_turn_context` | 3 runners | 4 of 6 fields wrong | **REMOVE** | serves a block no runner injects |
| `_build_workspace_block` (agentdb) | **none** | 0 uses; 50 LOC + `git` subprocesses | **REMOVE** | every runner discards it; AgentGate owns orientation |
| `_build_work_context_block` (agentdb) | **none** for serverless | 0 uses | **REMOVE** | same |
| Compaction checkpoint record | **none** (deleted in 0.8.0) | 0 since 11-25 | **REMOVE** | done; keep only reader compatibility |
| Conflict detection + `pending_conflicts` | 1 CLI command | 0 conflicts since 11-25 | **SIMPLIFY / make optional** | no prompt-path dependency; only `/conflicts` reads it |
| Lifecycle decay / thresholds | startup sweep | archived 0 rows ever | **REMOVE from default** | keeps 3 knobs that cannot fire at decay 0 |
| Semantic / workspace ranking | none (`scope=` never passed) | 0 records where they could matter | **MAKE OPTIONAL** | keep code, stop shipping as active weights |
| Reinforce (confidence) | automatic | no-op at confidence 1.0 | **SIMPLIFY** | count-only reinforcement is enough |
| Consolidation (auto + synthesis) | flag off | never ran | **REMOVE from default / re-spec** | see Part I §5.7; it is a second, weaker archive index |
| `exclude_key_prefixes` | `recall_exclusion.py` | active, exact | **RETAIN** | the only correct-scoping mechanism in the dependency set |
| `select_unique` | `managed_guidance.py` | wired, no selections configured | **RETAIN** | needed the moment duplicates exist (and they did) |
| `db.assets` (0.10.0 HEAD) | none | unreleased | **RETAIN (unbuilt)** | the neutral asset API matches the recommended boundary and has no consumers yet |
| `ingest.py` / `ingest_turns` | none | never called | **REMOVE (or ignore)** | a full ingestion path with no caller |

**Rows: 6 retain, 4 simplify/optional, 7 remove.** The removals are, in every case, things
AgentGate either never calls or calls and discards.

---

## 16. Revised recommendations for the final AgentDB specification

These **replace** Part I §6 where they differ; Part I §6 is preserved above for comparison.

### R1 — Write nothing the host cannot consume (highest priority, new)
The four write paths are all closed (§14.2). A specification that lists capture, compaction
summary, and consolidation as features describes **capability, not behaviour**. The spec must
state, per write path, the consumer that reads it and the call site that invokes it — or delete
the path. `write_compaction_summary` is the concrete case: it is called from three runners, is
unreachable, and produces zero rows (G2).

### R2 — Make observation the host's job, and give memory a tool-stream source (new)
Part I recommended "memory sourced from tool results" (P2-8). The cohort data sharpens it: the
host **already** has the record (§13.5), and the one writer that survived is a tombstone.
The spec should define a **single observation contract**: host emits tool-call/result/outcome
events with a stable reference; AgentDB decides what is durable and how it is recalled. Every
item in the retain/remove matrix resolves cleanly under that boundary.

### R3 — Treat the empty store as the primary signal, not a data-quality note (new)
22% of retrievals return nothing and 78% return only bookkeeping; **0 writes for 11 days**.
Evaluation of any ranking or consolidation change is impossible until a writer exists. The spec
must require an **acceptance dataset** before it requires weights: N sessions × M tool events,
with the outcome link that §12.1 shows is missing.

### R4 — Era-relative correctness (new)
Two Part I claims were era-dependent and are corrected:
- "zero records reached a prompt" — true from `2777452` (2026-11-25) onward only; before that,
  `2424416`'s verbatim path injected everything (§12.6).
- "97.6% false-positive conflicts" — was true only while checkpoint rows existed; conflict
  creation has been **0 since 2026-11-25** (§12.7).
Spec statements about memory behaviour must name the commit/version they describe.

### R5 — Carried forward from Part I, still valid
P0-1 define what a memory is · P0-2 archive as system of record · P1-4 one write per key ·
P1-5 fix or remove the prose-regex metadata fields · P1-6 task-level, linked outcomes ·
P1-7 audit retention · P2-9 tool-selection memory (now quantified in §13.1) · P2-10 scoped
recall (`scope=` never passed) · P3-12 free "nothing to recall" path.

---

## 17. Reproducing this analysis

All figures regenerate from artifacts already on disk, read-only:

```bash
# store copy (never the live file)
cp agentdb-workspace/database/agentdb.sqlite /tmp/adb_ro/agentdb_copy.sqlite
sqlite3 'file:/tmp/adb_ro/agentdb_copy.sqlite?mode=ro' ".tables"

# cohort boundaries
cd /Users/jm/Documents/github/agentgate
git log --date=short --format='%h|%ad|%s' -- core/injection.py runners/deepinfra.py
cd /Users/jm/Documents/github/agentdb && git log --date=short --format='%h|%ad|%s'

# era of a session (Slack ids are message timestamps)
python3 -c "import datetime;print(datetime.datetime.fromtimestamp(1796150511))"
```

Deterministic extraction rules used for §13: tool-call operations matched by regex on the
`arguments.command` string; failures paired by `tool_call_id`, never by text proximity; era
assigned by first `memory_retrieve` in `audit_log`, with the last-retrieve grouping reported
alongside so the reader can see the sensitivity (§12.4).

## 18. Addendum limitations

- **Era boundaries are commit-dated, not deploy-dated.** A commit on 2026-11-25 may have been
  deployed hours later; sessions that straddle a boundary are assigned per audit event, which is
  the finest granularity available **[U]** for exact process start times.
- **Boundary-asset presence cannot be verified** (§11.5): `## Your starting directory` /
  `## Repository map` appear in 0 recorded system prompts even in sessions after they shipped,
  because boundary assets live in `ephemeral_context`, which is not archived. Their effect is
  **[U]**, not "absent".
- **Only DeepInfra and Fireworks archives exist.** Local and Claude runners have no archive, so
  their cohort could not be measured at all.
- **The reconstructed assets §13.3 are reconstructions**, not stored memories: they are what a
  parent record *would* contain, derived by deterministic extraction. Each row names its source
  so a reviewer can check the derivation; none of them has ever existed in any store.
