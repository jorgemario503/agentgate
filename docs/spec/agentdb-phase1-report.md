# AgentDB Phase 1 — infrastructure simplification report

**Scope:** smallest backward-compatible path toward mechanism-only asset
management. Additive; no schema change, no removal, no behaviour change for any
existing consumer.
**Repos touched:** `~/Documents/github/agentdb` (source), AgentGate (one
integration test only).

---

## 1. The four open questions from §9 — answered

**Q1 · Is `gateway/` load-bearing for the permission model? — No.**
`gateway/adapter.py` is 58 lines: a base class holding `db` and `agent_id` and
declaring three no-op hooks (`prepare_turn`, `pre_tool_use`, `finalize_turn`).
Authorization lives entirely in `governance/permission_router.py` and is enforced
inside `interface/client.py` (`check_write` at :818/:1245, `check_read` at
:986/:1022/:1029). Removing gateway would change no permission outcome. It is
**still not removed** — its subclasses (`adapters/middleware.py`,
`claude_agent_sdk.py`, `hermes.py`) inherit from it, so removal is a Phase 2
question, not Phase 1.

**Q2 · Do consumers rely on default ranking order? — Yes, AgentGate does.**
All four runners call `prepare_turn_async` and consume the returned messages
without re-sorting (`runners/deepinfra.py:1947`, `fireworks.py:1218`,
`local.py:1223`, `claude.py:434`). Legacy ranking is therefore load-bearing and
must not change. Phase 1 leaves `retrieve()` and its composite scoring
completely untouched; the neutral path is a separate entry point.

**Q3 · Implicit or explicit expiry? — Already explicit at the mechanism level,
implicit only in rendering.** `expiry_time` is a stored column; the only
enforcement is a read-time filter in `client.py:1666`. Nothing sweeps. The
neutral API preserves this exactly: `find()` reports `asset.expired` and returns
the record unless the caller asks to exclude it. **No change needed.**

**Q4 · Is the semantic path separable? — Yes, and already off by default.**
`retrieval/algorithm.py:73` sets `weight_semantic = 0.0`; only `_build_ranker`
raises it when an embedding provider is configured. So "optional lexical,
semantic and ranked retrieval" is already the shipped reality for the rich path,
and the neutral path has no semantic component at all.

---

## 2. What was implemented

A single new module, `src/agentdb/interface/assets.py` (295 lines), reached as
`db.assets`. It delegates to the existing `MemoryStore` and the existing
permission router — no new storage, no new tables, no new abstraction layer over
the old one.

| Operation | Mechanism | Strategy it refuses to hold |
|---|---|---|
| `put(key, value, agent_id=, type=, origin=, metadata=, expires_at=)` | `AgentDB.write` (unchanged checks, audit, versioning) | no scoring, no classification |
| `get(key)` | `AgentDB.read` (permission-enforced) | no reinforcement on read |
| `find(agent_id=, type=, prefix=, include_expired=, limit=)` | `store.list_all`, insertion order | **no ranking whatsoever** |
| `relate` / `related` | records under a `relation:` key namespace | no inference, no similarity |
| `expire` / `delete` | `store.archive_record` / `delete_by_key` | no automatic sweep |
| `rank_by(assets, scorer)` | `sorted()` with a caller callable | no framework, no default weights |

### One extension to an existing function

`AgentDB.write` gained an optional `kind: str = "source"` parameter (6 lines).
The store already had the column and `MemoryRecord` already had the field; there
was simply no way to set it through the public API, so `type=` would have been
silently ignored. Default preserves every existing caller byte-for-byte.

That is the whole of the production change: **13 lines in `client.py`**, of which
6 are the parameter and 7 the `db.assets` wiring.

## 3. API examples

```python
db = AgentDB(memory_dir=Path("/tmp/agentgate"))

# Store an asset with a type and provenance evidence
db.assets.put(
    "memory/working/task-42",
    {"objective": "migrate users table"},
    agent_id="slack_assistant",
    type="working_note",
    origin="agent_inferred",
    metadata={"workspace_id": "/ws/42"},
    expires_at=datetime.now(timezone.utc) + timedelta(days=7),
)

# Direct and filtered retrieval — insertion order, no scoring
notes = db.assets.find(agent_id="slack_assistant", prefix="memory/working/")

# Explicit relationship, not an inferred one
db.assets.relate("memory/working/task-42", "memory/org/spec", "governed_by",
                 agent_id="slack_assistant")
spec = db.assets.related("memory/working/task-42", agent_id="slack_assistant")

# Optional ranking — one callable, no framework
by_size = db.assets.rank_by(notes, lambda a: len(str(a.value)))

# Explicit lifecycle
db.assets.expire("memory/working/stale", agent_id="slack_assistant")
```

## 4. Dependencies eliminated

**None removed in Phase 1**, deliberately. `notifications/`, `mcp_server.py`,
`embeddings/`, `lifecycle_manager.py` and the LLM synthesis path all remain. The
brief forbids removal until dependencies and permission implications are
understood, and Q1 established that `gateway/`'s consumers are its subclasses —
one question, not a green light.

What Phase 1 does establish is that the neutral path **imports none of them**:
`assets.py` has no reference to `providers/`, `openai`, `llm_fn`, `consolidation`
or `lifecycle_manager`. A consumer using only `db.assets` never touches an LLM.

## 5. LOC

| File | Δ |
|---|---|
| `src/agentdb/interface/assets.py` | **+295** (new) |
| `src/agentdb/interface/client.py` | **+13** |
| `tests/unit/test_assets_api.py` | **+207** (new) |
| AgentGate `tests/test_agentdb_assets_integration.py` | **+112** (new) |
| **net production** | **+308** |

Added, not removed. This is the honest shape of Phase 1: the brief asks for the
smallest path *toward* subtraction, and the subtraction itself is Phase 2+.

## 6. Tests

**AgentDB** (`/tmp/adbvenv`):
```
before: 667 passed, 4 skipped, 12 errors
after : 667 passed, 4 skipped, 12 errors   (+27 new, all passing)
```
The 12 errors are pre-existing and unrelated: `test_mcp_server.py` needs the
optional `mcp` package, which is not installed.

New coverage (`tests/unit/test_assets_api.py`, 27 tests):
direct retrieval and filtering, no-mandated-ranking (including "a ranking store
would float the multi-match record first; insertion order must win"), explicit
relationships and non-expansion, explicit lifecycle with no automatic sweep,
**no reinforcement or decay on read** (counters and confidence unchanged),
provenance recorded but not judged, and read **and** write permission enforcement.

**AgentGate**:
```
before: 1309 passed, 3 skipped
after : 1316 passed, 3 skipped
```
All 1309 existing tests unchanged; 7 new integration tests confirm AgentGate can
use the neutral surface, that its own `permissions.yaml` is still enforced
through that surface, and that the legacy ranking path still works on the same
store.

## 7. Governance tests

Two on the AgentDB side (write denial outside scope, read denial outside scope)
and one on the AgentGate side using AgentGate's real policy shape
(`can_read`/`can_write`). All raise `PermissionDenied` from the existing router —
the neutral API has no path around authorization because it calls
`AgentDB.write`/`read`, which enforce it.

## 8. Remaining coupling

- **`AssetAPI` holds `db._store`**, a private attribute. Chosen over adding
  public store accessors; a `db.store` property would be cleaner but expands the
  public surface for one consumer. Flagged as a Phase 2 cleanup.
- **Relations are records**, not rows in a `relations` table. This avoids a
  schema change entirely, at the cost of `related()` scanning the namespace.
  Fine at current volumes; a real table is the natural Phase 3 step.
- **`Asset.metadata`** projects a fixed set of existing columns. New metadata
  needs either a column or a JSON blob — deferred deliberately.
- **`write()` still performs conflict detection** on every write, including
  neutral ones. It is existing behaviour, not new coupling, but a caller who
  wants pure mechanism may not expect it.

## 9. Were schema changes necessary?

**No.** Everything above runs on the existing `memories` table, using the `kind`
column that already existed and the `relation:` key namespace for edges. The 34-column
table is unchanged, no migration was written, and no existing data is touched.
`kind` being previously unreachable through the public API was the only gap, and
it closed with one optional parameter.

## 10. What was not done

No removal of gateway, notifications, MCP, embeddings or lifecycle_manager. No
`RankingStrategy` framework. No lifecycle package. No ontology, graph or
classification. No production change to AgentGate beyond one new test file.
No merge, deployment or paid inference.
