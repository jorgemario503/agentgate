# SPEC-007 · Milestone plan

**Base commit:** `b59cb3f` · **Spec version:** 1.0 (approval-required)

Vertical slices, each independently verifiable. **M01 is the gate**: nothing is written to a real
store until the dry-run harness reproduces the 18 reconstructed assets.

| Milestone | Slice | Verifiable end state | Est. production LOC |
|---|---|---|---|
| M01 | Contracts + writer + dry-run validation | `core/memory/assets.py` builds a K asset from a structured observation; harness replays the 38-session dataset into a **temp** store and diffs against §13.3 | ~120 |
| M02 | Passive hook | `_run_handler` calls `on_tool_outcome`; failures produce K assets with evidence refs; no model calls | ~80 |
| M03 | Subtraction | prose producers removed; default path bypasses scoring/decay/conflict/consolidation behind a flag | ~-60 (net removal) |
| M04 | Discovery + overhead | K assets reach the model through `core/injection.py`; measured overhead reported before any storage decision | ~40 |

Net production change target: **≈180 LOC added, ≈60 removed**, no schema change, no new dependency.

## Dependency order

```
M01 ──► M02 ──► M03 ──► M04
```

M03 may start only after M02's AC-01–AC-06 pass, because removing the prose producers is only safe
once a structured producer exists.

## Validation dataset

- **Evidence:** 35 execution archives (`agent-sessions/*/*history*/*.json`), 2 399 `_artifacts`.
- **Current-behaviour priority:** E3/E4 cohort (§11.5) — 6 sessions, 2026-11-29 → 2026-12-06.
- **Golden assets:** the 18 reconstructed assets (§13.3), used as AC-05 oracle.
- **Never**: the live store at `agentdb-workspace/database/agentdb.sqlite` (read-only copies only).
