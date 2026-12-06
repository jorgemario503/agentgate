# M02 — Final report (validated against upstream `bbeca8a`, subtraction S1–S4)

**Base:** frozen candidate `3b021f2` · **Upstream:** agentdb `bbeca8a` · **Candidate:** `4533006`

## Pinned dependency

Both packages identify as `0.10.0`, so the pin is not the version string:

| Artifact | Pin |
|---|---|
| agentdatabase commit | `bbeca8a52b326d503f5dba40f8572ef99d0ee7f8` |
| wheel | `/tmp/adb_wheel/agentdatabase-0.10.0-py3-none-any.whl` |
| wheel sha256 | `2410a45661f397558b0f8feaf7e543e55eec6a35cdeeeac5edc413c4a4dce29c` |
| wheel vs source | `store.py`, `assets.py`, `client.py` **byte-identical** (verified) |

AgentGate resolves the editable source at the same commit, so the test run and the wheel
exercise the same code.

## 1. End-to-end validation (real contract, no shim)

`tests/test_memory_end_to_end.py` — **10 tests, all passing**:

| Requirement | Test |
|---|---|
| Persistence through the shared path | `test_turn_experience_persists_through_the_real_contract` |
| Restart | `test_persistence_is_observable_after_a_restart` |
| Evidence recovery from the archive | `test_evidence_is_recoverable_from_the_archive_after_persistence` |
| Interrupted turns (finalized ≠ succeeded) | `test_interrupted_turn_persists_and_keeps_ok_calls` |
| Authorization (deny-by-default) | `test_authorization_failure_is_reported_and_writes_nothing` |
| Concurrency | `test_concurrent_turn_writes_leave_one_live_record_per_key` |
| Rollback | `test_rollback_keeps_the_previous_turn_record_live` |

These tests **skip with a stated reason** when the installed package lacks `replace=`, so they
cannot pass vacuously on the old contract.

### Two test defects found and fixed during validation (not worked around)

1. **Stale in-process cache.** The concurrency assertion read `db.assets.find()`, which reflects
   only that handle's memory — the writers committed through their own handles. It reported
   "0 live" while SQLite held exactly 1. Now asserted against the file, with the reason recorded
   in a comment. **The product was correct; the test was lying.**
2. **Rollback expectation.** `persist_turn_experience` deliberately swallows errors, so
   `pytest.raises(Boom)` could never fire. Rewritten to assert the *observable* contract: returns
   `None`, records a problem, and leaves the previous record live with its original id.

## 2. Logical identity vs version-specific ids

| Property | Result |
|---|---|
| Logical identity | the **key** (`memory/experience/<session>/turn-NNNN`) is stable across versions |
| Record id | a **new id per version**; the superseded row is archived, never deleted |
| Relationships | explicit relations survive replacement and resolve to the new version |
| Repeat growth | **one live record** regardless of repetition; one archived row per replacement |

## 3 & 4. Gate coverage and measured overhead

The gate test is no longer an inversion. It is a matrix:

| Test | Asserts |
|---|---|
| `test_gate_refuses_when_the_contract_is_unsupported` | `append` ⇒ `can_write_durably() is False`, writer refuses, **nothing appended** |
| `test_gate_permits_when_the_contract_is_supported` | `replace` ⇒ `can_write_durably() is True`, write succeeds |
| `test_gate_matches_whichever_contract_is_actually_installed` | adapts to the environment; `can_write_durably(db) is (policy == "replace")` |

The "unsupported" case is a real `AgentDB` with exactly one capability removed, not a mock of
the store — verified that it reports `append` while the real package reports `replace`.

**Measured (DeepInfra/Fireworks/Local share one path):**

| Metric | Value |
|---|---|
| Persist per turn | **p50 1.210 ms**, p95 1.708 ms, mean 1.267 ms |
| Turn record size | 509 B (3 occurrences) |
| Storage per archived version | **~257 B** logical; ~1 KB file growth per replacement |
| 500 identical replacements | live = **1**, archived rows = 500, file +532 KB |
| 6-thread barrier race | **1 live, 6 retained, 0 errors** |

Growth is **linear in replacements, not duplicative** — the designed retention cost of keeping
history rather than overwriting it.

## 5. Subtraction S1–S4

| # | Action | Result |
|---|---|---|
| **S1** | `derive.py` → `tools/archive_derivation.py` | −138 production; no runtime caller (verified) |
| **S2** | 4 `build_*` → `tools/asset_prototypes.py` | −82 production; no runtime caller (verified); prototype research preserved |
| **S3** | `_retire_previous` removed; `put_parent_asset` passes `replace=True` | −53 production; the host workaround is gone |
| **S4** | `probe_neutral_write` → tests | −2 production; the safety gate itself is unchanged and still tested |
| S5 | deferred | — |
| S6 | `_skill_facts` retained | — |

## 6. Suite and LOC

```
$ PYTHONPATH=$PWD .venv/bin/python -m pytest -q
1657 passed, 5 skipped in 9.00s
```
(The 1 test previously skipped at `3b021f2` — restart through a real store — now runs.)

**Non-overlapping production LOC vs `a326c1d`:** **+825 / −299**.
Validation tooling moved out of production: `tools/` **+242**.

| Production file | Δ |
|---|---|
| `core/memory/observe.py` | +605 |
| `core/memory/__init__.py` | −82 (206 lines now: contracts only) |
| `core/memory/assets.py` | +2 / −53 |
| `core/memory/derive.py` | −138 (moved) |
| `runners/*` | +210 / −24 |
| `docs/runner-surface-contract.md` | +8 / −2 |

## AC-05 — tracked, unchanged

reproducible **3** · deferred **10** · out-of-scope **5**. No fixture moved; the memory model is
still only partly validated.

## Remaining limitations

1. **No compaction/session-close integration test** — the turn path is validated; the session
   summary path is untouched by M02.
2. **Claude runner remains uncovered** (no `ToolResult` boundary); documented, not implemented.
3. **`_environment` is still unset by any runner**, so environment resolves to `local` by default.
4. **Archived versions accumulate without a retention policy** — 257 B each, unbounded. Deliberate
   (history is preserved), but it needs a decision before long-lived deployments.
5. **S5 remains** — three per-runner `_persist_turn_experience` methods (~90 LOC) could collapse
   to one shared function; deferred by the owner and not attempted.
6. **The upstream wheel is local-only and version-ambiguous** (0.10.0, same as shipped). Pinning by
   commit/hash is the only reliable reference until a release is cut.
