# Upstream candidate verification (consumer-side, read-only)

**Upstream candidate:** agentdb `bbeca8a` ("feat(assets): atomic replacement…"), built from
baseline `9e35279` / 0.10.0.
**Consumer:** AgentGate frozen at `3b021f2`.
**Note:** AgentGate's working tree is **unmodified** by this verification.

## What was checked, and the result

| Check | Result |
|---|---|
| `AgentDB.write` accepts `replace=` | **yes** (`inspect.signature`) |
| `db.assets.put` accepts `replace=` | **yes** |
| `MemoryStore.write_replacing` present | **yes** |
| Wheel installs in a clean venv | **yes**, 2 replacements → **1 live asset** |
| `core.memory.observe.write_policy` | **`"replace"`** (was `"append"`) |
| `can_write_durably()` | **True** (was `False`) — the production gate opens |
| `test_persisted_turn_experience_survives_reopen` | **passed** (previously **skipped**) |
| AgentGate memory suite | **64 passed, 1 failed** |

## The single failure is the intended signal

`tests/test_memory_integration.py::test_production_gate_still_closed_on_installed_package`
asserts `write_policy(db) == "append"` and `can_write_durably(db) is False` — i.e. it asserts the
gate is **closed**. Against the candidate it observes `"replace"` / `True`.

That test exists precisely to prove the shim could not be mistaken for the shipped contract. Now
that the contract ships, the assertion is stale: it should be inverted to assert the gate is
**open** and that a real end-to-end write leaves one live record. **That change is M02 scope, not
this upstream task**, and was not made.

## Consequence for the freeze

The §A5 resumption precondition is now **met**. The queued end-to-end validation can proceed
against the real implementation:
persistence, idempotency, authorization, restart and measured overhead — then the bounded
subtraction pass (S1–S4) in the owner's stated order.

## Measured overhead upstream (reported by the implementer, reproducible)

| Operation | p50 | p95 |
|---|---|---|
| append (default) | 1.003 ms | 1.279 ms |
| replace, same key | 1.059 ms | 1.273 ms |
| replace, unique keys | 1.019 ms | 1.340 ms |

~0.6% at p50; within noise at p95. 8-thread simultaneous race: **1 live row, 8 retained, 0 errors**.
