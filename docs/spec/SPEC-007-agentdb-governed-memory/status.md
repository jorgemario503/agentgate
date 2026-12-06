# SPEC-007 · Status

**Spec version:** 1.0 · **State:** `approval-required` · **Base:** `b59cb3f`

## Current position

| Stage | State |
|---|---|
| Phase 1 requirements | **done** — decisions DEC-901..911 supplied by the owner; problem and reconciliation written |
| Phase 1 design baseline | **awaiting human approval** |
| Phase 2 master spec + plan | **written** (`spec.md`, `plan.md`) — awaiting approval of the same baseline |
| Phase 3 implementation | **not started** |

## Blocking decisions

| ID | Blocks | Question |
|---|---|---|
| Q-01 | M02 | source of `turn_num` for a tool call |
| Q-02 | M02 | dedupe scope for environment facts |
| Q-03 | M03 | `/conflicts` compatibility |
| Q-04 | M01 | compactness bound (1 KB assumed) |

Q-04 is written into M01 with the recommended default (1 KB); if it is not confirmed, M01's
acceptance bound changes but no code does.

## Not started, and deliberately so

- No runner edited.
- No file under `runners/`, `core/` or `agentdb-workspace/` modified.
- No write to any database, live or copy.
- No model interaction.

## Next action

Human approval of the `spec.md` baseline (§2 decisions restated as contracts, §9 open questions
answered or defaulted). Then M01 only.
