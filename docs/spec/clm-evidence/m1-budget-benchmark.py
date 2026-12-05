"""CLM M1 context-budget benchmark (offline, deterministic).

Reports the gate's behaviour across the approved synthetic budgets and archive
growth factors, for a set of conversation shapes that stress different parts of
the projection.

Budgets are **benchmark configurations**, not claims about any model's real
capacity.

Usage
-----
    .venv/bin/python docs/spec/clm-evidence/m1-budget-benchmark.py
    .venv/bin/python docs/spec/clm-evidence/m1-budget-benchmark.py --markdown
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from core.context.budget import (  # noqa: E402
    BudgetOutcome,
    ContextBudget,
    ContextBudgetExceeded,
)
from core.context.estimation import Estimator  # noqa: E402
from core.context.limits import ContextLimit, LimitSource  # noqa: E402
from core.context.projection import (  # noqa: E402
    ProjectionPolicy,
    ReductionLevel,
    project,
)

BUDGETS = (32_768, 65_536, 131_072, 262_144, 1_048_576)
GROWTH_FACTORS = (1, 2, 4, 10)
RESERVED_OUTPUT = 4_096


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _turn(index: int, *, command: str, result: str, assistant: str = "") -> list[dict]:
    return [
        {"role": "user", "content": f"step {index}"},
        {
            "role": "assistant",
            "content": assistant or None,
            "tool_calls": [{
                "id": f"call-{index}",
                "type": "function",
                "function": {"name": "Bash", "arguments": json.dumps({"command": command})},
            }],
        },
        {"role": "tool", "tool_call_id": f"call-{index}", "content": result},
    ]


def normal_conversation(turns: int) -> list[dict]:
    messages = [{"role": "system", "content": "system prompt " * 20}]
    for i in range(turns):
        messages.extend(_turn(i, command=f"echo step{i} " + "x" * 200, result="ok\n" * 100))
    return messages


def long_single_turn(blocks: int) -> list[dict]:
    """One user turn containing a very large tool payload."""
    body = "".join(f"line {i} of a long running log\n" for i in range(blocks * 1000))
    return [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "analyze the log"},
        {
            "role": "assistant", "content": None,
            "tool_calls": [{
                "id": "big", "type": "function",
                "function": {"name": "Bash", "arguments": json.dumps({"command": "cat app.log"})},
            }],
        },
        {"role": "tool", "tool_call_id": "big", "content": body},
        {"role": "assistant", "content": "the log shows steady progress"},
    ]


def large_arguments(turns: int) -> list[dict]:
    return [
        {"role": "system", "content": "system"},
        *[
            m for i in range(turns)
            for m in _turn(
                i,
                command="cat > /tmp/f.py <<'PY'\n" + "value = 1\n" * 500 + "PY",
                result="wrote /tmp/f.py",
            )
        ],
    ]


def large_results(turns: int) -> list[dict]:
    return [
        {"role": "system", "content": "system"},
        *[
            m for i in range(turns)
            for m in _turn(i, command=f"pytest -q #{i}", result="PASSED\n" * 2000)
        ],
    ]


def many_calls_per_message(turns: int) -> list[dict]:
    messages = [{"role": "system", "content": "system"}]
    for i in range(turns):
        calls = [
            {
                "id": f"c{i}-{j}", "type": "function",
                "function": {"name": "Read", "arguments": json.dumps({"file_path": f"/f{j}.py"})},
            }
            for j in range(4)
        ]
        messages.append({"role": "user", "content": f"inspect batch {i}"})
        messages.append({"role": "assistant", "content": None, "tool_calls": calls})
        for j in range(4):
            messages.append({"role": "tool", "tool_call_id": f"c{i}-{j}", "content": "body\n" * 200})
    return messages


def large_mandatory(turns: int, size: int) -> list[dict]:
    """A mandatory instruction large enough to dominate the budget."""
    messages = [{"role": "system", "content": "system\n" + "MANDATORY " * size}]
    for i in range(turns):
        messages.append({"role": "user", "content": f"CONSTRAINT: rule {i} must hold."})
        messages.append({"role": "assistant", "content": "understood"})
    return messages


def unresolved_interaction(turns: int) -> list[dict]:
    messages = [{"role": "system", "content": "system"}]
    for i in range(turns):
        messages.extend(_turn(i, command="true", result="ok"))
    messages.append({
        "role": "assistant", "content": None,
        "tool_calls": [{
            "id": "pending", "type": "function",
            "function": {"name": "Bash", "arguments": json.dumps({"command": "deploy.sh"})},
        }],
    })
    return messages


def grow(messages: list[dict], factor: int) -> list[dict]:
    """Replicate an archive to simulate unbounded history growth."""
    system = [m for m in messages if m.get("role") == "system"]
    rest = [m for m in messages if m.get("role") != "system"]
    return system + [dict(m) for _ in range(factor) for m in rest]


# ---------------------------------------------------------------------------
# Measurement
# ---------------------------------------------------------------------------

def run_case(name: str, archive: list[dict], budget_tokens: int) -> dict:
    budget = ContextBudget(
        limit=ContextLimit("benchmark-model", budget_tokens, LimitSource.CATALOG),
        reserved_output=RESERVED_OUTPUT,
        estimator=Estimator(),
    )
    policy = ProjectionPolicy()

    archive_estimate = budget.measure(archive).estimated_input
    chosen = None
    attempted = 0
    for level in policy.allowed_levels:
        attempted += 1
        projection = project(
            archive, level=level, policy=policy,
            session_id="bench", workspace_id="ws",
            estimate=lambda msgs: budget.measure(msgs).estimated_input,
        )
        if budget.fits(projection.messages):
            chosen = projection
            break

    if chosen is None:
        report = budget.measure(
            archive, reduction_level=int(policy.allowed_levels[-1]),
            reduction_passes=attempted,
        )
        return {
            "case": name,
            "budget": budget_tokens,
            "archive_messages": len(archive),
            "archive_tokens": archive_estimate,
            "projected_messages": 0,
            "projected_tokens": 0,
            "utilization": None,
            "level": policy.allowed_levels[-1].name,
            "full_fidelity": 0,
            "stubbed": 0,
            "compacted": 0,
            "consolidated": 0,
            "gate": "REJECTED",
            "outcome": report.outcome.value,
        }

    measured = budget.measure(chosen.messages)
    return {
        "case": name,
        "budget": budget_tokens,
        "archive_messages": len(archive),
        "archive_tokens": archive_estimate,
        "projected_messages": len(chosen.messages),
        "projected_tokens": measured.estimated_input,
        "utilization": measured.utilization,
        "level": chosen.level.name,
        "full_fidelity": chosen.stats.full_fidelity_messages,
        "stubbed": chosen.stats.stubbed_tool_calls,
        "compacted": chosen.stats.compacted_results,
        "consolidated": chosen.stats.consolidated_turns,
        "gate": "PERMITTED",
        "outcome": measured.outcome.value,
    }


CASES = {
    "normal multi-turn": lambda: normal_conversation(40),
    "extremely long single turn": lambda: long_single_turn(6),
    "large tool-call arguments": lambda: large_arguments(20),
    "large tool results": lambda: large_results(20),
    "many calls per message": lambda: many_calls_per_message(20),
    "large mandatory instructions": lambda: large_mandatory(20, 20_000),
    "unresolved tool interaction": lambda: unresolved_interaction(25),
    "mandatory exceeds budget": lambda: large_mandatory(5, 400_000),
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--markdown", action="store_true",
                        help="emit a Markdown table instead of plain text")
    parser.add_argument("--growth", action="store_true",
                        help="also report archive growth 1x/2x/4x/10x")
    args = parser.parse_args()

    rows: list[dict] = []
    for case_name, build in CASES.items():
        archive = build()
        for budget in BUDGETS:
            rows.append(run_case(case_name, archive, budget))

    if args.growth:
        for factor in GROWTH_FACTORS:
            grown = grow(normal_conversation(40), factor)
            for budget in BUDGETS:
                rows.append(run_case(f"growth x{factor}", grown, budget))

    if args.markdown:
        print("| case | budget | archive msgs | archive est | projected msgs | "
              "projected est | util | level | full | stub | cmpt | cons | gate |")
        print("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    else:
        print(f"{'case':30} {'budget':>9} {'arc msg':>8} {'arc est':>10} "
              f"{'prj msg':>8} {'prj est':>9} {'util':>6} {'level':>14} "
              f"{'full':>5} {'stub':>5} {'cmpt':>5} {'cons':>5}  gate")

    for r in rows:
        util = "-" if r["utilization"] is None else f"{r['utilization']:.0%}"
        if args.markdown:
            print(f"| {r['case']} | {r['budget']:,} | {r['archive_messages']:,} | "
                  f"{r['archive_tokens']:,} | {r['projected_messages']:,} | "
                  f"{r['projected_tokens']:,} | {util} | {r['level']} | "
                  f"{r['full_fidelity']:,} | {r['stubbed']:,} | {r['compacted']:,} | "
                  f"{r['consolidated']:,} | {r['gate']} |")
        else:
            print(f"{r['case']:30} {r['budget']:>9,} {r['archive_messages']:>8,} "
                  f"{r['archive_tokens']:>10,} {r['projected_messages']:>8,} "
                  f"{r['projected_tokens']:>9,} {util:>6} {r['level']:>14} "
                  f"{r['full_fidelity']:>5,} {r['stubbed']:>5,} {r['compacted']:>5,} "
                  f"{r['consolidated']:>5,}  {r['gate']}")

    print()
    print("Budgets are benchmark configurations, not claims about any model.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
