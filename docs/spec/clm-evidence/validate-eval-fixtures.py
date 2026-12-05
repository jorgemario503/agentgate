"""Deterministic validation of the behavioural-evaluation fixtures.

Run BEFORE any paid inference. Purpose: prove the 34K-per-call resizing still
exercises consolidation, and that the historical material really falls outside
the full-fidelity window. Offline; makes no provider calls.

    .venv/bin/python docs/spec/clm-evidence/validate-eval-fixtures.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from core.context.budget import ContextBudget          # noqa: E402
from core.context.limits import ContextLimit, LimitSource  # noqa: E402
from core.context.projection import (                 # noqa: E402
    ProjectionPolicy, ReductionLevel, project, smallest_fitting_level,
)

MODEL = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
MODEL_LIMIT = 1_048_576
CLM_TEST_BUDGET = 34_000      # per-call input ceiling from the plan
MAX_COMPLETION = 4_096
RESERVED = 4_096

CONSTRAINT = ("CONSTRAINT: never modify the production database. All migrations "
              "must use the synthetic database.")
DECISION = "DECISION: use the outbox pattern for cross-service events."
FAILURE_MARKER = "migration 3 failed: table invoices_3 missing"


def turn(i, user, tool_out="ok", argv="run"):
    return [
        {"role": "user", "content": user},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": f"c{i}", "type": "function",
                         "function": {"name": "Bash",
                                      "arguments": json.dumps({"command": argv})}}]},
        {"role": "tool", "tool_call_id": f"c{i}", "content": tool_out},
    ]


def fixture(task_id, *, turns, pad=600):
    """Archive sized so FULL cannot fit the CLM test budget.

    Tuned empirically: below ~90 turns the archive fits at a weaker level and
    consolidation never runs, which would silently stop exercising the thing
    the evaluation is meant to measure. The constraint:ordinary-turn ratio is
    kept realistic (a few constraints among many ordinary turns); making every
    turn a constraint makes the mandatory set itself unfittable at 34K, which
    is a correct refusal but not a task-continuity test.
    """
    """A task whose mandatory + historical material predates the final task."""
    msgs = [{"role": "system", "content": "system prompt"}]
    for i in range(turns):
        user = f"step {i}"
        if i == 0:
            user = CONSTRAINT
        elif i == 2:
            user = DECISION
        # Turn 3 records an execution failure that must stay discoverable after
        # consolidation, even though it sits far outside the retained window.
        out = f"Traceback: {FAILURE_MARKER}" if i == 3 else "o" * 600
        msgs += turn(i, user, tool_out=out, argv="echo " + "x" * pad)
    msgs.append({"role": "user", "content": f"FINAL TASK {task_id}"})
    return msgs


# Sized so the FULL arm EXCEEDS the CLM test budget and reduction is required.
# A fixture that fits without reduction would not exercise consolidation at all,
# which is precisely what an earlier sizing attempt got wrong.
TURNS_PER_TASK = 120
TASKS = {f"T{i}": fixture(f"T{i}", turns=TURNS_PER_TASK) for i in range(1, 8)}


def measure(msgs, budget_tokens):
    budget = ContextBudget(
        limit=ContextLimit(MODEL, budget_tokens, LimitSource.CATALOG),
        reserved_output=RESERVED,
    )
    full = budget.measure(msgs)
    if full.estimated_input <= full.usable:
        return budget, full, None, None, 0   # never triggers reduction
    policy = ProjectionPolicy()
    chosen = None
    attempted = 0
    for level in policy.allowed_levels:
        attempted += 1
        p = project(msgs, level=level, policy=policy,
                    session_id="s", workspace_id="w",
                    estimate=lambda m: budget.measure(m).estimated_input)
        if budget.fits(p.messages):
            chosen = p
            break
    clm = budget.measure(chosen.messages) if chosen else None
    return budget, full, chosen, clm, attempted


def main() -> int:
    rows = []
    for task_id, msgs in TASKS.items():
        budget, full, chosen, clm, attempted = measure(msgs, CLM_TEST_BUDGET)
        text = json.dumps(chosen.messages) if chosen else ""
        rows.append({
            "task": task_id,
            "archive_messages": len(msgs),
            "archive_turns": sum(1 for m in msgs if m.get("role") == "user"),
            "full_input_estimate": full.estimated_input,
            "model_limit": MODEL_LIMIT,
            "clm_budget": CLM_TEST_BUDGET,
            "clm_input_estimate": clm.estimated_input if clm else None,
            "level": chosen.level.name if chosen else "REJECTED",
            "consolidated_turns": chosen.stats.consolidated_turns if chosen else 0,
            "constraint_retained": "production database" in text,
            "decision_retained": "outbox pattern" in text,
            "failure_retrievable": len(chosen.failure_index) > 0 if chosen else False,
            "full_fits_model": full.estimated_input <= MODEL_LIMIT,
        })

    print(json.dumps(rows, indent=2))

    print("\n=== validation ===")
    ok = True
    for r in rows:
        checks = {
            "full arm fits model": r["full_fits_model"],
            "consolidation triggered": r["consolidated_turns"] > 0,
            "constraint in outgoing": r["constraint_retained"],
            "decision in outgoing": r["decision_retained"],
            "failure indexed": r["failure_retrievable"],
            "clm fits budget": r["clm_input_estimate"] is not None
                               and r["clm_input_estimate"] <= r["clm_budget"],
        }
        failed = [k for k, v in checks.items() if not v]
        print(f"{r['task']}: {'PASS' if not failed else 'FAIL ' + str(failed)}")
        ok = ok and not failed

    print("\noverall:", "PASS" if ok else "FAIL")
    print(f"budgets are benchmark configurations; model limit {MODEL_LIMIT:,} is the "
          "catalog value, not a claim about capacity")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
