# M02 — activation, rollback and operational verification

Validated against the **published** `agentdatabase==0.11.0` from PyPI (not a local wheel).

**Validated version: 0.11.0.** `requirements.txt` carries the supported range
(`agentdatabase>=0.11.0`); 0.11.0 is the release M02 was validated against. The runtime contract
check in step 2 is what actually gates the feature — not the version string.

## 1. Activation

With governed memory enabled, DeepInfra, Fireworks, and Local capture tool outcomes. The
writer requires atomic replacement and a `can_write` grant for `memory/experience/`.
The bundled policy includes this grant. For a custom policy, add the prefix to the applicable
agent scopes, including any explicit entries for agents that should capture turns.

| Step | Command / condition | Expected |
|---|---|---|
| 1. Dependency | `pip install -r requirements.txt` | resolves `agentdatabase` at **0.11.0 or later** |
| 2. Verify contract | `python -m pip show agentdatabase` and run the AgentDB contract check in [CI](../../../../../../../.github/workflows/ci.yml) | `0.11.0` or later, with atomic replacement and exact prefix exclusion available |
| 3. Start the bot | normal start | `AgentDB(...)` initialises; no `AgentDBInitError` |
| 4. First turn | complete a turn with a recorded tool outcome | one `memory/experience/<session-slug>/turn-<turn-id>` asset written at finalize |

If the installed write API lacks `replace=`, the writer declines the experience write and
reports that atomic replacement is unavailable. The agent continues its turn. Install the
supported dependency before checking capture.

## 2. Verification in operation

Use the AgentDB SQLite file at `<AGENTDB_MEMORY_DIR>/database/agentdb.sqlite` in read-only mode
to inspect counts. The default bot scope provides write access only for this namespace.
An operator with an explicit read grant can fetch a known key with
`db.assets.get(key, agent_id=operator_id)`. In 0.11.0, `assets.find(agent_id=...)`
filters by the same identity for both authorization and authorship.

| Check | How | Expected |
|---|---|---|
| Assets are being written | inspect `memories` with `key LIKE 'memory/experience/%'` | one key per captured turn and agent |
| One live record per turn | count rows for the exact `(key, agent_id)` with `archived = 0` | exactly 1 |
| History preserved | count rows for the exact `(key, agent_id)` with `archived = 1` | one archived row per replacement |
| No duplicates on repeat | retry persistence for the same session and turn key | still 1 live record, conflicts unchanged |
| Conflicts not created | `select count(*) from conflicts` | unchanged (neutral path creates none) |
| Size stays near target | measure serialized value size | 1 KiB target, with evidence capped at eight references |

A current record has `turn_id` and `archive_ref`. Open `archive_ref` relative to the
platform session base. Each `message_index` selects an entry in that JSON array. Verify the
`tool_call_id` against the entry's `result` and inspect its `call`, `result`, and `observation`.
The `result` is the provider-facing tool message. When an original artifact was saved, the
observation includes its ID. The file contains all captured entries, including those omitted
from the bounded AgentDB record. A redelivery can update the live record and preserve the
earlier evidence file. This identity governs persistence and does not deduplicate tool execution.

When file details would crowd out the first inline evidence reference, new records
store exact `file_counts` and leave `files` empty. The counts include confirmed
read, write, and edit operations with paths, including repeated operations on
the same path. The archive holds the full path and outcome for each operation.
See the [first live capture sample](../../../../M02-operational-assessment.md).

Legacy `turn-NNNN` records still use indexes into the saved conversation history and can have
unresolvable references after that history was trimmed. No migration rewrites legacy records.

## 3. Rollback

Three levels, least to most disruptive. **None deletes existing memory.**

| Level | Action | Effect |
|---|---|---|
| **A. Stop capturing** | remove the experience write grant from the applicable agent scopes and restart the bot | AgentDB denies future writes to the namespace and existing records remain in the store |
| **B. Disable memory entirely** | set `AGENTDB_ENABLED=false` and restart | the bot runs without AgentDB |

The shared recall policy excludes `memory/experience/` on every runner. Keeping the default
read restrictions also protects existing records if a bot is rolled back to code that predates
that recall policy.

## 4. Preservation guarantees

| Asset | Effect of M02 |
|---|---|
| Existing sessions (`agent-sessions/`) | **unread, unmodified** |
| Execution archives (`*_history/*.json`) | read only — the history flush writes the *current* session's file, as before |
| Existing memory assets | never deleted, never rewritten; replacement is scoped to the writing agent's key |
| Generic model recall | excludes `memory/experience/` even when a custom policy grants reads |
| Workspace configuration | AgentDB manages `config/memory.yaml`. Passive capture needs no changes to that file. |

## 5. Retention

The capture writer keeps one live version per key and agent. Keep the evidence files alongside
the session data for as long as retained experience refers to them. The original temporary-store
benchmark measured about 0.5 KB for a typical turn record and 584 B logical or 1,085 B of file
growth per archived version. Those measurements predate the evidence files. Measure
`_turn_evidence/` separately from SQLite during rollout. AgentDB's general lifecycle follows
its own settings. See [AgentDB setup](../../../../../../../README.md#agentdb-governed-memory--enabled-by-default).

## 6. Known limitations

- **`[mcp]` extra pins `mcp<2.0`** in agentdatabase 0.11.0. The server code supports 2.x, but the
  extra blocks installing it that way. Tracked for **0.11.1**; not an M02 dependency.
- **Claude runner is not covered** — no structured `ToolResult` boundary. Deferred.
- The M03 follow-up shares turn finalization and uses confirmed file-tool activity for session summaries.
  See [current milestone status](../../../../status.md).
