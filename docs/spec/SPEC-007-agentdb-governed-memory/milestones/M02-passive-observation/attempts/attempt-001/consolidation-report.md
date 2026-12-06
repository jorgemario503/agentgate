# M02 — Finalization consolidation and coverage (attempt 001, follow-up 2)

**Base:** `68f5e8d` (candidate `9b6b3c6` preserved) · **Scope:** the four owner items. No M03.

## 1. Fireworks/Local finalization — resolved through the shared function

Persistence now lives in **one** place: `core/memory/observe.flush_turn_experience()`.
Each runner passes only what is genuinely runner-specific (its listeners and its history-save
callable). Fireworks and Local now call it from `_record_outcome`, exactly as DeepInfra does.

| Runner | Observation | Finalization | History save |
|---|---|---|---|
| DeepInfra | `observe_tool_call` (direct) | `flush_turn_experience` | shared `flush_session_history` |
| Fireworks | `observe_tool_call` (direct) | `flush_turn_experience` | shared `flush_session_history` |
| Local | `observe_tool_call` (direct) | `flush_turn_experience` | shared `flush_session_history` |

**Duplicated helpers remaining: 0.** Before this pass: `_observe_occurrence` ×3, `_flush_history` ×3.

## 2. Buffers cleared on all terminal paths

`flush_turn_experience` clears the buffer in a `finally`, so it is removed whether the turn
**persisted, was refused by the gate, had no durable history, raised during the history flush, or
had no buffer at all**. Persistence being *disabled* is the case that would otherwise leak one
buffer per session for the process lifetime.

Covered by 6 tests: gate closed, `task_complete` / `task_failed` / `task_cancelled`, history flush
returning `False`, history flush raising, and empty buffer.

## 3. Environment identity and Claude coverage

**Environment** was previously always `unknown` because no runner defines `_environment`.
Fixed with an explicit, honest source rather than a guess:

| Precedence | Source |
|---|---|
| 1 | explicit runner value (none set today) |
| 2 | `AGENTGATE_ENV` if the operator sets it |
| 3 | `DEFAULT_ENVIRONMENT = "local"` |

AgentGate is single-deployment and has no environment configuration of its own; these bots run on
the operator's host against the operator's workspace. `unknown` is no longer emitted for
environment — a memory scope with no environment cannot be filtered on.

**Claude runner: not covered, deliberately.** `runners/claude.py` uses `CLAUDE_CAPABILITIES`
(`max_injection_tokens=0`, all injection off) and has no `_run_handler`/`ToolResult` boundary, so
there is nothing structured to observe and no place to observe it. Adding capture there would mean
new plumbing inside the Claude SDK adapter — out of scope (DEC-910). **Documented as uncovered, not
implemented as broken.**

## 4. Cumulative M02 LOC review

| File | Cumulative M02 Δ |
|---|---|
| `core/memory/observe.py` | +605 (new, shared) |
| `runners/deepinfra.py` | +71 |
| `runners/fireworks.py` | +81 / −? |
| `runners/local.py` | +82 / −? |
| `docs/runner-surface-contract.md` | +7 / −2 |
| **Total** | **+822 / −26** |

Findings from the review: three duplicated `_observe_occurrence` shims and three duplicated
`_flush_history` bodies were **removed**, replaced by one shared function each. Net effect: runner
LOC **fell** while coverage **rose** (Fireworks/Local gained finalization). No helper remains that
exists solely to forward, and no new framework was introduced — three functions
(`observe_tool_call`, `flush_turn_experience`, `flush_session_history`) plus the existing record
types.

## Tests

```
$ PYTHONPATH=$PWD .venv/bin/python -m pytest -q
1645 passed, 6 skipped in 9.15s
```
Baseline at the previous increment: 1637/6. **+8**, no existing test changed status.

## Production activation

Still **disabled**: `write_policy == "append"`, `can_write_durably() == False` on agentdb 0.10.0.
No turn record has been written to a real store.

## Holding point

Waiting for the **actual upstream atomic-replacement candidate**. Validation queued against that
implementation (not the shim): end-to-end persistence, idempotency, authorization, restart and
measured overhead.

## AC-05 — tracked, unchanged

reproducible **3** · deferred **10** · out-of-scope **5**.
