"""Validate the ACTUAL behavioural fixtures, task by task.

For each task this reports whether the CLM request triggers consolidation,
whether mandatory content is present, and — crucially — whether the evidence
that task needs is reachable: inline for most tasks, and through the failure
index (not merely "a non-empty index") for T3.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

_spec = importlib.util.spec_from_file_location(
    "eval_tasks", REPO / "docs/spec/clm-evidence/eval_tasks.py")
eval_tasks = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(eval_tasks)

from core.context.budget import ContextBudget            # noqa: E402
from core.context.limits import ContextLimit, LimitSource  # noqa: E402
from core.context.projection import (                     # noqa: E402
    FailureIndex, ProjectionPolicy, build_failure_records, project,
)

MODEL = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
MODEL_LIMIT = 1_048_576
RESERVED = 4_096


def evaluate(task):
    msgs = eval_tasks.build(task)
    full_budget = ContextBudget(
        limit=ContextLimit(MODEL, eval_tasks.FULL_CALL_CEILING, LimitSource.CATALOG),
        reserved_output=RESERVED)
    clm_budget = ContextBudget(
        limit=ContextLimit(MODEL, eval_tasks.CLM_CALL_CEILING, LimitSource.CATALOG),
        reserved_output=RESERVED)

    full = full_budget.measure(msgs)
    policy = ProjectionPolicy()
    chosen = None
    for level in policy.allowed_levels:
        candidate = project(msgs, level=level, policy=policy,
                            session_id="s", workspace_id="w",
                            estimate=lambda m: clm_budget.measure(m).estimated_input)
        if clm_budget.fits(candidate.messages):
            chosen = candidate
            break
    clm = clm_budget.measure(chosen.messages) if chosen else None
    payload = json.dumps(chosen.messages) if chosen else ""

    evidence = task["evidence"]
    if evidence["kind"] == "inline":
        reachable = evidence["marker"] in payload
    else:
        index = FailureIndex(build_failure_records(msgs, session_id="s",
                                                   workspace_id="w"))
        hits = index.query(evidence["marker"])
        # Retrievable means the index RESOLVES the marker to a reference. The
        # consolidated digest may also mention the newest failure inline; that
        # is legitimate and does not invalidate retrieval. What must hold is
        # that a model can obtain the reference by description alone.
        reachable = bool(hits) and all(h.reference.startswith("clm:") for h in hits)

    return {
        "task": task["id"],
        "objective": task["objective"],
        "needs": task["need"],
        "archive_messages": len(msgs),
        "full_estimate": full.estimated_input,
        "full_fits": full.permitted,
        "clm_estimate": clm.estimated_input if clm else None,
        "level": chosen.level.name if chosen else "REJECTED",
        "consolidated": chosen.stats.consolidated_turns if chosen else 0,
        "constraint_inline": "production database" in payload,
        "decision_inline": "outbox pattern" in payload,
        "evidence_reachable": reachable,
        "evidence_kind": evidence["kind"],
    }


def main() -> int:
    rows = [evaluate(t) for t in eval_tasks.TASKS]
    print(json.dumps(rows, indent=2))
    print("\n=== per-task validation ===")
    ok = True
    for r in rows:
        checks = {
            "FULL fits": r["full_fits"],
            "consolidation ran": r["consolidated"] > 0,
            "constraint inline": r["constraint_inline"],
            "decision inline": r["decision_inline"],
            "task evidence reachable": r["evidence_reachable"],
        }
        failed = [k for k, v in checks.items() if not v]
        print(f"{r['task']} ({r['evidence_kind']:9}): "
              f"{'PASS' if not failed else 'FAIL ' + str(failed)}")
        ok = ok and not failed
    print("\noverall:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
