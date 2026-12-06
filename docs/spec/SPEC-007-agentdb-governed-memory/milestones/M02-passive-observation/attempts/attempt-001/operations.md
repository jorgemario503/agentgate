# M02 — activation, rollback and operational verification

Validated against the **published** `agentdatabase==0.11.0` from PyPI (not a local wheel).

**Validated version: 0.11.0.** `requirements.txt` carries the supported range
(`agentdatabase>=0.11.0`); 0.11.0 is the release M02 was validated against. The runtime contract
check in step 2 is what actually gates the feature — not the version string.

## 1. Activation

Memory production is **on by default** for the three open-model runners (DeepInfra, Fireworks,
Local) once the dependency is present. There is no new flag to enable it; the write gate is the
capability check itself.

| Step | Command / condition | Expected |
|---|---|---|
| 1. Dependency | `pip install -r requirements.txt` | resolves `agentdatabase` at **0.11.0 or later** |
| 2. Verify contract | `python -c "import inspect;from agentdb import AgentDB;print('replace' in inspect.signature(AgentDB.write).parameters)"` | `True` |
| 3. Start the bot | normal start | `AgentDB(...)` initialises; no `AgentDBInitError` |
| 4. First turn | any tool call | one `memory/experience/<session>/turn-NNNN` asset written at finalize |

**If step 2 prints `False`** the installed package predates 0.11.0. The writer **refuses** every
turn write and reports
`turn experience not persisted (…): agentdb lacks atomic replace; append fallback refused`.
This is deliberate: appending would leave duplicate live rows. Memory production is off;
**nothing else is affected** — the agent runs normally, only passive capture is disabled.

## 2. Verification in operation

| Check | How | Expected |
|---|---|---|
| Assets are being written | `db.assets.find(prefix="memory/experience/", agent_id="<agent>")` | one entry per turn |
| One live record per turn | same query, count entries for one key | exactly 1 |
| History preserved | `find(..., include_archived=True)` | one archived row per replacement |
| No duplicates on repeat | run the same turn twice | still 1 live record, still 0 conflicts |
| Conflicts not created | `select count(*) from conflicts` | unchanged (neutral path creates none) |
| Fill is bounded | value size of any turn record | ≤ 1 KB |

A turn record carries `occurrence_count` and `evidence_omitted`; when omissions exist, the
archive remains authoritative for the full set — the asset is a bounded summary, not a census.

## 3. Rollback

Three levels, least to most disruptive. **None deletes existing memory.**

| Level | Action | Effect |
|---|---|---|
| **A. Stop capturing** | leave `agentdatabase<0.11.0` installed, or point `AGENTDB_MEMORY_DIR` at a fresh store | writer refuses; nothing is written. Existing archives, sessions and memory assets are untouched. |
| **B. Disable memory entirely** | `AGENTDB_ENABLED=false` (existing switch) | no AgentDB calls at all; the agent runs without memory. Injection behaviour reverts to pre-M02 (`core/injection.py` unchanged by M02). |
| **C. Revert the code** | `git revert` the M02 merge | runners return to their prior behaviour. No schema change was made, so the store remains readable by both versions. |

**What rollback does not need:** no database migration, no cleanup of already-written turn
records (they are inert data in `memory/experience/`, outside the recall path until M04), and no
change to `permissions.yaml` or `memory.yaml`.

## 4. Preservation guarantees

| Asset | Effect of M02 |
|---|---|
| Existing sessions (`agent-sessions/`) | **unread, unmodified** |
| Execution archives (`*_history/*.json`) | read only — the history flush writes the *current* session's file, as before |
| Existing memory assets | never deleted, never rewritten; replacement is scoped to the writing agent's key |
| Injection behaviour | **unchanged** — `core/injection.py` is not modified by M02 |
| `permissions.yaml` / `memory.yaml` | unchanged |

## 5. Retention

Consumer-defined. M02 writes at most one ~0.5 KB record per turn and never decays, deduplicates,
consolidates or deletes. Measured cost: ~584 B logical / ~1 085 B file per archived version of a
rewritten key. Operators who want retention must act outside the library.

## 6. Known limitations

- **`[mcp]` extra pins `mcp<2.0`** in agentdatabase 0.11.0. The server code supports 2.x, but the
  extra blocks installing it that way. Tracked for **0.11.1**; not an M02 dependency.
- **Claude runner is not covered** — no structured `ToolResult` boundary. Deferred.
- **S5 deferred** — three per-runner `_persist_turn_experience` methods remain.
