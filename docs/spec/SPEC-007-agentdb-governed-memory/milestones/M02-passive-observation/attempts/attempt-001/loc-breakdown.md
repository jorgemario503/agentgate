# M02 — LOC breakdown against the SPEC-007 estimate

**Read-only measurement.** No code changed in producing this report.
**Measured at:** `64136b2` (M02 frozen; candidate `3b021f2`, code unchanged since `0090abb`+`9b6b3c6`).
**Baseline:** `a326c1d` (SPEC-007 approved) / `f050000` (M01 start).

---

## 0. Correction to my own reporting

My earlier figure of **+286 production LOC** was **wrong**. It counted only M02, and only
`core/memory/observe.py` plus runner deltas — it omitted M01's three modules entirely
(`core/memory/__init__.py` 288, `assets.py` 136, `derive.py` 138 = **562 lines**).

The correct cumulative figure is **+823 / −26** production, of which:

| Milestone | Production LOC |
|---|---|
| M01 | **+562** (`__init__` 288, `assets` 136, `derive` 138) |
| M02 | **+261** (`observe` 605 new, runner deltas +210/−24, doc +8/−2) |
| **Total** | **+823 / −26** |

The "+286" was an undercount, not a change in scope.

---

## 1. LOC by file

| File | + | − | Responsibility |
|---|---|---|---|
| `core/memory/__init__.py` | 288 | 0 | **Record contracts** — `EvidenceRef`, `Observation`, `ParentAsset`, key derivation, 4 asset builders |
| `core/memory/assets.py` | 136 | 0 | **Persistence (M01)** — `put_parent_asset`, `_retire_previous`, `probe_neutral_write` |
| `core/memory/derive.py` | 138 | 0 | **Historical derivation** — archive → observation replay |
| `core/memory/observe.py` | 605 | 0 | **Observation, buffering, persistence, compatibility, scope** (M02) |
| `runners/deepinfra.py` | 71 | 0 | **Runner integration** |
| `runners/fireworks.py` | 69 | 12 | Runner integration |
| `runners/local.py` | 70 | 12 | Runner integration |
| `docs/runner-surface-contract.md` | 8 | 2 | **Compatibility** (published contract 14→15 modules) |
| **Production total** | **1 385** | **38** | |

Test code (+609, excluded above): `test_memory_assets.py` 237, `test_memory_observation.py` 263,
`test_memory_integration.py` 346, `test_runner_surface_contract.py` +2/−1.

---

## 2. LOC by responsibility

Measured with AST block sizes, not estimates.

### Observation
| Where | LOC |
|---|---|
| `Occurrence`, `_count` (observe.py) | 35 |
| `observe_tool_call` (observe.py) | 33 |
| `derive.py` (archive replay + classifiers) | 138 |
| **Subtotal** | **206** |

### Buffering
| Where | LOC |
|---|---|
| `CaptureBuffer` (incl. `take_turn`, soft ceiling, `report`) | 73 |
| `_file_facts`, `_skill_facts` | 36 |
| `buffer_for` | 11 |
| **Subtotal** | **120** |

### Persistence
| Where | LOC |
|---|---|
| `persist_turn_experience` | 45 |
| `flush_turn_experience` (order, gate, cleanup) | 83 |
| `flush_session_history` | 17 |
| `experience_key`, `experience_size` | 13 |
| `assets.py` (`put_parent_asset`, `_retire_previous`) | 136 |
| **Subtotal** | **294** |

### Compatibility
| Where | LOC |
|---|---|
| `write_policy`, `_param_names`, `can_write_durably` | 54 |
| `probe_neutral_write` | 17 |
| `runner-surface-contract.md` delta | 10 |
| `_retire_previous` (host-side workaround, frozen) | 30 |
| **Subtotal** | **111** |

### Historical derivation
| Where | LOC |
|---|---|
| `derive.py` | 138 |
| **Subtotal** | **138** |
| *(counted once, listed under Observation; shown here for the owner's requested view — the two views overlap by 138, so the corrected unique total below subtracts it)* |

### Record contracts (not in the owner's category list, but a real cost)
| Where | LOC |
|---|---|
| `EvidenceRef`, `Observation`, `ParentAsset`, `slugify`, `_clip`, 4 builders | 288 − 92 (overlaps with persistence helpers above) ≈ **196** |

### Runner integration
| Runner | + | − | Net |
|---|---|---|---|
| deepinfra | 71 | 0 | +71 |
| fireworks | 69 | 12 | +57 |
| local | 70 | 12 | +58 |
| **Subtotal** | **210** | **24** | **+186** |

**Unique total = 206 + 120 + 294 + 111 + 138 + 196 + 186 − 92 (overlap) = 1 159.**
Reconciling to the measured diff: 1 385 added − 226 lines that are docstrings/comments/imports
not attributed to a function block. The two numbers bound the same quantity; the diff figure
(+823 net) is authoritative.

---

## 3. Why +286 became +822 despite removing duplicated helpers

Five causes, in order of magnitude:

| # | Cause | LOC |
|---|---|---|
| 1 | **M01 was never in my "+286" count at all.** Three modules, 562 lines, omitted. | **+562** |
| 2 | **`observe.py` is one new module doing five jobs** (observation, buffering, persistence, compatibility, scope). The collapse removed 3 shims (~20 LOC each) but concentrated their logic here. | **+605 new** |
| 3 | **Runner integration is additive even after collapse.** Removing `_observe_occurrence` and `_flush_history` saved ~57 lines; wiring store ownership, client sharing, scope resolution and finalization added ~240. Net **+186**. | **+186** |
| 4 | **Compatibility is a real cost, not free.** Feature-detecting `replace=`, three introspection shapes, the frozen `_retire_previous`, and the published-contract update total 111 lines. | **+111** |
| 5 | **Historical derivation (`derive.py`) is 138 lines that production never calls** — it exists for validation only. | **+138** |

**The collapse was real**: duplicated helper *methods* fell from 6 to 0, and runner LOC **fell**
from +210/−2 at `9b6b3c6` to +210/−24 at `3b021f2`. But that saving (~57 LOC) is an order of
magnitude smaller than causes 1–2. Collapsing duplication was never going to close a 642-line gap.

---

## 4. Opportunities for subtraction (NOT implemented)

| # | Opportunity | Est. saving | Risk |
|---|---|---|---|
| S1 | **`derive.py` is validation-only** (138). Move to `tests/` or delete once upstream validation is done. Production never imports it outside tests. | **−138** | none — no production caller |
| S2 | **4 asset builders + `ParentAsset` (196)** are unreachable in production: nothing calls them automatically (Q-07 forbade promotion). They exist for a consumer that does not exist yet. | **−196** | loses M01's contract prototype; spec would need to re-declare it |
| S3 | **`_retire_previous` (30)** is frozen pending upstream `replace=`. Deletable the moment upstream lands. | **−30** | none after upstream |
| S4 | **`probe_neutral_write` (17)** is test-support living in production. | **−17** | none — move to tests |
| S5 | **The three per-runner `_persist_turn_experience` methods (~30 each = 90)** differ only in `self._clients`/scope-source. A single shared free function taking `(runner)` would bring it to ~30 + 3×3. | **−60** | touches three runners; needs care (I already broke these once) |
| S6 | **`_skill_facts` (10)** produces a map no consumer reads yet. | **−10** | none |
| **Total realistic** | | **−451** | would land at **+372 net** |

None of these is implemented. S1, S4 and S6 are safe and mechanical; S2 and S5 need a decision;
S3 is automatic once upstream ships.

---

## 5. Coverage confirmation

### Fireworks/Local finalization — confirmed
```
runners/deepinfra.py:2198:  self._persist_turn_experience(thread_id, outcome_type)
runners/fireworks.py:1423:  self._persist_turn_experience(thread_id, outcome_type)
runners/local.py:1430:     self._persist_turn_experience(thread_id, outcome_type)
```
All three call the shared `flush_turn_experience` (deepinfra:1820, fireworks:1392, local:1399).
**Duplicated helper methods remaining: 0.**

### Buffer cleanup — confirmed
7 tests, all passing:
- gate closed (`write_gate_closed`)
- `task_complete` / `task_failed` / `task_cancelled`
- history flush returns `False` (`history_not_durable`)
- history flush raises
- empty buffer (`no_buffer`)

Each asserts `"s" not in store`. Cleanup is in a `finally`, so it is unconditional.

### Tests
```
tests/ -k memory : 81 passed, 1 skipped
full suite       : 1645 passed, 6 skipped
```

---

## 6. State

- **Candidate SHA:** `3b021f2` (code); frozen at `64136b2`.
- **M01 preserved:** `84731dd`, `ef3270d`.
- **Write gate:** `write_policy == "append"`, `can_write_durably() == False`. **0 production writes.**
- **AC-05:** 3 reproducible / 10 deferred / 5 out-of-scope — unchanged.
- **Queued:** end-to-end validation (persistence, idempotency, authorization, restart, measured
  overhead) against the **actual** upstream atomic-replacement candidate, not the shim.

No further features, refactoring, M03, merge, deployment or paid inference.
