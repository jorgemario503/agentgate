# M02 — Upstream precondition check (subtraction pass withheld)

**Date:** 2026-12-06 · **Freeze:** `3b021f2` maintained · **No code changed.**

## Finding: the precondition is not met

The bounded subtraction pass (S1–S4) is authorized **after successful end-to-end validation**
against the upstream atomic-replacement implementation. That implementation **does not exist**.

Verified, read-only:

| Check | Result |
|---|---|
| `agentdb` HEAD | `9e35279` — *"feat(assets): neutral, mechanism-only asset API as db.assets"* |
| Installed version | **0.10.0** (`4faba34`) |
| `AgentDB.write` accepts `replace=` | **No** (`inspect.signature` → no such parameter) |
| `src/agentdb/**` contains `write_replacing` or `replace: bool` | **No** |
| Uncommitted work in the agentdb tree | none (only an untracked `build/`) |
| Branches | `main`, `feat/*`, `docs/*`, **`learned-claims-v1`** |
| Any commit mentioning "atomic replacement" | `80546f1`, on **`learned-claims-v1` only** — *not* an ancestor of HEAD |
| Does that commit add `write(replace=)` | **No** — it replaces *claims* via `dataclasses.replace` inside the learned-claims lifecycle |

`learned-claims-v1` is the **deferred** milestone archived by
`docs/spec/agentdb-scoped-learned-knowledge.md` ("Deferred. Implemented and archived at branch
`learned-claims-v1` / tag `learned-claims-v1-archive`"). It is not the neutral-write contract
SPEC-007 §A3 proposes, and it is not merged.

## Consequence

- The queued **end-to-end validation** (persistence, idempotency, authorization, restart,
  measured overhead) **cannot run** — there is nothing to validate against but the shim, which
  the owner explicitly excluded.
- The **subtraction pass is therefore withheld**. S1–S4 remain authorized-in-principle and
  unexecuted. Removing `_retire_previous` (S3) or moving `derive.py`/`probe_neutral_write` (S1,
  S4) before upstream lands would either break the current gate behaviour or remove tooling the
  validation will need.

## What was preserved

- Freeze at `3b021f2` (code) — unchanged; verified `git diff --stat 3b021f2 HEAD -- core/
  runners/ tests/` is empty.
- Write gate still closed: `write_policy == "append"`, `can_write_durably() == False`.
- 0 production writes.
- Prototype research, AC-05 (3 / 10 / 5), observation coverage, durability ordering and buffer
  cleanup all intact.

## Non-overlapping production LOC breakdown (requested)

Measured at `3b021f2`, read-only, partitioned so no line is counted twice.

| # | Responsibility | Files / symbols | LOC | Overlap rule |
|---|---|---|---|---|
| 1 | **Record contracts** | `core/memory/__init__.py` minus builders and `_clip`/`slugify` helpers | 288 − 106 = **182** | builders attributed to #2; helpers to #6 |
| 2 | **Prototype builders (S2 candidates)** | 4 × `build_*` | **69** | unique |
| 3 | **Historical derivation (S1 candidate)** | `core/memory/derive.py` | **138** | unique; no production caller |
| 4 | **Observation** | `Occurrence`, `_count`, `observe_tool_call` | **68** | unique |
| 5 | **Buffering** | `CaptureBuffer`, `_file_facts`, `_skill_facts`, `buffer_for` | **120** | unique |
| 6 | **Persistence** | `persist_turn_experience`, `flush_turn_experience`, `flush_session_history`, `experience_key`, `experience_size`, `assets.py` | **294** | `_clip`/`slugify` counted here |
| 7 | **Compatibility** | `write_policy`, `_param_names`, `can_write_durably`, contract doc | **64** | unique |
| 8 | **Scope metadata** | `environment_label`, `resolve_scope_metadata`, `UNKNOWN` | **60** | unique |
| 9 | **Temporary workaround (S3 candidate)** | `_retire_previous` | **30** | unique |
| 10 | **Diagnostic probe (S4 candidate)** | `probe_neutral_write` | **17** | unique |
| 11 | **Runner integration** | runner deltas, net | **186** | unique |
| | **Total** | | **1 228** | |

Reconciliation: 1 228 (by responsibility) vs **+823 net** (by diff) — the difference is
docstrings/comments/imports/blank lines that belong to a block but not to a behaviour. Both are
reported; neither double-counts. **S1–S4 total 254 LOC (138 + 69 + 30 + 17), i.e. 31% of net.**

## Resumption condition

When a released `agentdatabase` accepts an atomic-replacement write (or a candidate is supplied
for review), then, in this order: end-to-end validation → S1, S2, S3, S4 → full suite → final
M02 review candidate.
