# M02 — consolidated record

**Milestone:** M02 · **Attempt:** 001 · **Spec:** SPEC-007 v1.0 + Amendments 1–4
**Outcome:** merged as AgentGate PR #66, merge SHA `05ad0d2`, validated candidate `d7a6291`.
**Upstream:** `agentdatabase==0.11.0` (PyPI; agentdb `c4e4a6b`, tag `v0.11.0`).

This report records the original merge validation. The current [operations guide](attempts/attempt-001/operations.md)
covers the default write grant and the recall exclusion added after that validation.

> **Consolidation note.** This replaces nine incrementally-written reports from the same attempt
> (`implementation-report`, `integration-gaps-report`, `release-readiness`, `consolidation-report`,
> `final-report`, `loc-breakdown`, `upstream-precondition-check`, `upstream-candidate-verification`,
> `pr-description`). Those files are retired; **git history retains them verbatim** for anyone who
> needs the original wording. Every measured figure below is preserved here.
> `operations.md` remains separate — it is an operator procedure, not a report.

---

## 1. What was built

Passive memory production from **actual execution outcomes**, replacing prose heuristics.

| Level | Record | Bounded by |
|---|---|---|
| Occurrence | in-memory per session, then the archive | session length |
| Turn experience | one `db.assets.put(..., replace=True)` per `(session_id, turn_num)` under `memory/experience/` | 1 per turn, ≤1 KB |
| Knowledge | **nothing automatic** (Q-07) | — |

Observed at the execution boundary for every status: `ok`, `failed`, `denied`, `invalid`,
`skipped`, `interrupted`. No model call, no inference, no injection change.

### Files (production)

| File | Role |
|---|---|
| `core/memory/observe.py` | `Occurrence`, `CaptureBuffer`, `observe_tool_call`, `flush_turn_experience`, `flush_session_history`, `write_policy`/`can_write_durably`, scope metadata |
| `core/memory/__init__.py` | record contracts (`EvidenceRef`, `Observation`, `ParentAsset`) |
| `core/memory/assets.py` | `put_parent_asset` through `db.assets` |
| `runners/{deepinfra,fireworks,local}.py` | observation call site + shared finalization |
| `tools/archive_derivation.py` | archive→observation replay (validation only, no runtime caller) |
| `tools/asset_prototypes.py` | the four `build_*` builders (no runtime caller) |

## 2. Validation

### End-to-end, against the published package
Virtualenv moved off the local editable source onto PyPI (`direct_url: none (from index)`;
installed `store.py`/`assets.py` hash-match the wheel RECORD).

| Behaviour | Result |
|---|---|
| Atomic persistence | pass |
| Authorization | pass |
| Restart | pass |
| Interrupted turns | pass |
| Evidence recovery | pass |
| Buffer cleanup (3 session-close tests) | pass |
| Concurrency (6-thread barrier) | 1 live / 6 retained / 0 errors |
| Rollback | pass — prior record restored live with its original id |

**13 passed, 0 skipped** — none skipped, so the write gate is genuinely open on the published
artifact.

### Test-count progression across the attempt
`1597 → 1617 → 1637 → 1645 → 1657 → 1660 → 1706` (final figure at the merged tree includes the
usage-ledger tests that arrived on `main`). No pre-existing test ever changed status.

### Measured overhead and storage
| Metric | Value |
|---|---|
| Persist per turn | p50 **1.210 ms**, p95 1.708 ms, mean 1.267 ms |
| Observation cost | **0.92 µs** per occurrence |
| Flush cost | ~1.57 ms per turn |
| Turn record size | ~501–509 B (3 occurrences), ceiling 1 024 B |
| Retained per archived version | **584 B logical** / **1 085 B file** (**1.86×**) |
| 500 identical replacements | 1 live, 500 archived, file +532 KB |

The 1.86× gap is 4 KB page fill plus index pages, not duplication. **Retention is
consumer-defined** — nothing decays, deduplicates, consolidates or deletes.

## 3. Defects found and fixed during the milestone

| # | Defect | How found |
|---|---|---|
| 1 | **Buffer leaked at session close** — `close_client` never touched `_capture` | proved before fixing (`buffer after close: True`) |
| 2 | **Flush ordered after the client was dropped** — durability guard then correctly refused; an interrupted turn's work was lost | my own test caught it |
| 3 | **Dead `_environment` lookups** on three runners implied state no runner holds | removed. An explicit caller label takes precedence over `AGENTGATE_ENV`, then `local` is the fallback. |
| 4 | **`_retire_previous` host workaround** | removed once upstream shipped `replace=` (S3) |
| 5 | Three duplicated `_observe_occurrence` shims, three `_flush_history` bodies | collapsed to one shared function each |
| 6 | Test read back assets anonymously, denied by the merged authorization fix | fixed to read as the writing agent |

## 4. Subtraction (S1–S4)

| # | Action | LOC |
|---|---|---|
| S1 | `derive.py` → `tools/archive_derivation.py` (no runtime caller) | −138 production |
| S2 | four `build_*` → `tools/asset_prototypes.py` (no runtime caller) | −82 production |
| S3 | `_retire_previous` removed; `put_parent_asset` passes `replace=True` | −53 production |
| S4 | `probe_neutral_write` → tests | −2 production |

**S5 deferred** (three per-runner `_persist_turn_experience` methods).
**S6 retained** (`_skill_facts`).

## 5. Production LOC

Executable only, versus the SPEC-007 baseline:

| File | + | − |
|---|---|---|
| `core/memory/observe.py` | 605 | 0 |
| `core/memory/__init__.py` | 206 | 0 |
| `core/memory/assets.py` | 85 | 0 |
| `runners/deepinfra.py` | 80 | 0 |
| `runners/local.py` | 79 | 12 |
| `runners/fireworks.py` | 78 | 12 |
| `core/agentdb.py` | 1 | 1 |
| **Total** | **1134** | **25** |

Not runtime: tests **+1258**, validation tooling `tools/` **+242**, documentation **+3465**.

### Why the original estimate grew
The first figure (+286) was wrong: it omitted M01's 562 lines entirely. With that corrected,
`observe.py` concentrates five responsibilities (observation, buffering, persistence,
compatibility, scope) and runner integration is additive even after the shim collapse. The
duplication removal saved ~57 lines — real, but an order of magnitude smaller than the omission.

## 6. Logical identity versus record ids

| Concept | Behaviour |
|---|---|
| **Logical identity** | the **key** — `memory/experience/<session-slug>/turn-NNNN`, stable across replacements |
| **Record id** | a new UUID per version; the superseded row is archived, never deleted |
| **Relations** | store `from_key → to_key`, so they resolve across versions without update |
| **Evidence refs** | `(session_id, message_index, tool_call_id)` address the **archive**, not the record id |

**Consumers must persist keys, never record ids.**

## 7. Upstream coordination

- AgentDB 0.11.0 built from `bbeca8a`; the release integration surfaced that the remote branch had
  already merged read-authorization fixes (`fix/asset-read-authorization`, #25). The release was
  rebased onto it rather than forced. Only `CHANGELOG.md` conflicted.
- `INSERT OR REPLACE` was evaluated and rejected upstream: `id` is the PRIMARY KEY and `key` has no
  unique constraint, so it replaces *by id* — duplicating on a fresh id, destroying identity on a
  reused one.
- Published artifact hashes (PyPI): wheel `926675e9…9d84f`, sdist `07f4388f…f11c0a`. Local rebuilds
  differ; **wheel hashes are not reproducible**, the commit+tag is the durable pin.

## 8. Known limitations

1. **Session-close integration only** — the turn path is validated; the AgentDB session-summary
   path is untouched.
2. **Claude runner uncovered** — `CLAUDE_CAPABILITIES` disables injection and there is no
   `ToolResult` boundary. Deferred.
3. **`_environment` is set by no runner** — environment resolves to `local` by default.
4. **Archived versions accumulate without retention** (~584 B logical each). Deliberate.
5. **S5 remains** — three per-runner `_persist_turn_experience` methods.
6. **`find()` conflates caller identity with the author filter** upstream — track for M03/M04.
7. **`[mcp]` extra pins `mcp<2.0`** upstream although the code supports 2.x — tracked for 0.11.1.

## 9. Acceptance criteria

| ID | State |
|---|---|
| AC-01, AC-02, AC-04, AC-06, AC-09 … AC-14 | covered by the M01/M02 validation |
| AC-03, AC-07, AC-08 | broader default-path bypass, scoped discovery, and prose-producer removal remain open |
| **AC-05** | **OPEN** — 3 reproducible / 10 deferred / 5 out-of-scope of the 18 fixtures; carried to M03–M04. Exact reproduction (≥14/18) still **unmet**. |
