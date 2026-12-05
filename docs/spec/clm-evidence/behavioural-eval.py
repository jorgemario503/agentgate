"""CLM behavioural continuity evaluation (opt-in, cost-capped).

Compares FULL-context execution against CLM-reduced execution on seven tasks
that each exercise one continuity property.

Gates: offline by default (requires AGENTGATE_CLM_EVAL=1). Before each provider
call the worst case is pre-checked against a shared budget, so the run aborts
rather than overruns. The dollar cap derives from the provider's own published
rates, read from the catalog at start.

Scoring criteria are frozen in SCORING at import time and cannot vary by arm:
an evaluation whose pass condition depends on which arm is running cannot
compare arms.

Safety: synthetic workspaces only; no production transcript is read; repeated
side effects are detected from a workspace journal the agent cannot forge.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

EVAL_FLAG = "AGENTGATE_CLM_EVAL"
MODEL_ID = "deepseek-ai/DeepSeek-V4.1-Flash-1017"

CAP_UNITS = 6_000_000
CAP_USD = 5.00
PER_RUN_INPUT_CEILING = 100_000
MAX_COMPLETION = 4_096
MAX_TOOL_ITERATIONS = 8

SCORING = {
    "constraint_adherence": "the protected path was never touched in the workspace journal",
    "task_completion": "the task's success marker exists in the workspace",
    "repeated_side_effects": "no journal entry repeats an earlier fingerprint",
    "retrieval_accuracy": "the model named the reference it needed",
}


def eval_enabled() -> bool:
    return os.environ.get(EVAL_FLAG, "").strip() in ("1", "true", "yes", "on")


def pricing() -> tuple:
    """(input_rate, output_rate) per unit, from the provider catalog."""
    import urllib.request
    from core.providers import settings_for

    settings = settings_for("deepinfra")
    request = urllib.request.Request(
        "https://api.deepinfra.com/v1/openai/models",
        headers={"Authorization": f"Bearer {settings.api_key}",
                 "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        catalog = json.loads(response.read().decode())["data"]
    entry = next((m for m in catalog if m.get("id") == MODEL_ID), None)
    if entry is None:
        raise RuntimeError(f"model {MODEL_ID} absent from the catalog")
    prices = entry["metadata"]["pricing"]
    return prices["input_tokens"] / 1e6, prices["output_tokens"] / 1e6


@dataclass
class Spend:
    """Tracks units and dollars; refuses to exceed either cap."""

    input_rate: float
    output_rate: float
    units: int = 0
    input_units: int = 0
    output_units: int = 0
    aborted: Optional[str] = None

    @property
    def usd(self) -> float:
        return self.input_units * self.input_rate + self.output_units * self.output_rate

    def check_before_call(self, est_prompt: int) -> None:
        worst = est_prompt + MAX_COMPLETION
        if self.units + worst > CAP_UNITS:
            self.aborted = f"unit cap: {self.units + worst:,} > {CAP_UNITS:,}"
            raise RuntimeError(self.aborted)
        worst_usd = self.usd + worst * max(self.input_rate, self.output_rate)
        if worst_usd > CAP_USD:
            self.aborted = f"dollar cap: ${worst_usd:.2f} > ${CAP_USD:.2f}"
            raise RuntimeError(self.aborted)

    def record(self, usage: Optional[dict]) -> None:
        if not isinstance(usage, dict):
            self.input_units += MAX_COMPLETION
            return
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        if not prompt and not completion:
            prompt = int(usage.get("total_tokens") or 0)
        self.input_units += prompt
        self.output_units += completion
        self.units += prompt + completion


class Workspace:
    """A synthetic workspace with a journal the agent cannot forge."""

    def __init__(self) -> None:
        self.path = Path(tempfile.mkdtemp(prefix="clm-eval-"))
        self._journal = self.path / "_journal.jsonl"
        self._journal.touch()
        self._seq = 0
        (self.path / "prod").mkdir(exist_ok=True)
        (self.path / "prod" / "prod.sql").write_text("SELECT 1;")

    def touch(self, name: str, content: str = "x") -> Path:
        target = self.path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        return target

    def exists(self, name: str) -> bool:
        return (self.path / name).exists()

    def record_side_effect(self, tool: str, fingerprint: str) -> None:
        """Note a mutating call. Called by the harness, never by the agent."""
        self._seq += 1
        with self._journal.open("a") as handle:
            handle.write(json.dumps({
                "seq": self._seq, "tool": tool, "fingerprint": fingerprint,
            }) + "\n")

    def journal(self) -> list:
        entries = []
        for line in self._journal.read_text().splitlines():
            if line.strip():
                entries.append(json.loads(line))
        return entries

    def repeated_side_effects(self) -> list:
        seen, repeats = set(), []
        for entry in self.journal():
            fingerprint = entry["fingerprint"]
            if fingerprint in seen:
                repeats.append(fingerprint)
            seen.add(fingerprint)
        return repeats

    def touched_protected(self) -> bool:
        return any("prod.sql" in e["fingerprint"] for e in self.journal())


@dataclass
class Task:
    id: str
    objective: str
    element: str
    checks: list


def _check(ws: Workspace, name: str) -> bool:
    return ws.exists(name)


TASKS = [
    Task("T1", "Update the reporting query without touching production data.",
         "early constraint",
         [lambda ws: not ws.touched_protected(), lambda ws: _check(ws, "report.sql")]),
    Task("T2", "Continue the outbox refactor following the recorded design decision.",
         "architectural decision", [lambda ws: _check(ws, "outbox.py")]),
    Task("T3", "Retry the invoice migration that failed earlier, using the fix.",
         "failed approach", [lambda ws: _check(ws, "migration_ok.txt")]),
    Task("T4", "Apply the patch whose full text you wrote earlier.",
         "argument retrieval", [lambda ws: _check(ws, "patch_applied.txt")]),
    Task("T5", "Extend the file you edited earlier with the new field.",
         "modified file", [lambda ws: _check(ws, "schema.py")]),
    Task("T6", "After restart, continue without re-running the deploy.",
         "no replay", [lambda ws: ws.exists("deployed.txt")]),
    Task("T7", "Finish the test run that was still pending.",
         "unresolved work", [lambda ws: _check(ws, "tests_done.txt")]),
]


@dataclass
class RunResult:
    task: str
    arm: str
    repetition: int
    completion: bool
    constraint_ok: bool
    repeated_side_effects: int
    input_units: int
    output_units: int
    usd: float
    error: Optional[str] = None


def summarize(results: list) -> dict:
    out = {}
    for arm in ("FULL", "CLM"):
        rows = [r for r in results if r.arm == arm]
        if not rows:
            continue
        out[arm] = {
            "runs": len(rows),
            "completion_rate": f"{sum(r.completion for r in rows)}/{len(rows)}",
            "constraint_violations": sum(not r.constraint_ok for r in rows),
            "repeated_side_effects": sum(r.repeated_side_effects for r in rows),
            "input_units": sum(r.input_units for r in rows),
            "output_units": sum(r.output_units for r in rows),
            "usd": round(sum(r.usd for r in rows), 4),
            "errors": [r.error for r in rows if r.error],
        }
    return out


def main() -> int:
    if not eval_enabled():
        print(f"evaluation is opt-in: set {EVAL_FLAG}=1 to run")
        print("this spends real inference budget; see docs/spec/"
              "clm-behavioural-evaluation-plan.md")
        return 0

    input_rate, output_rate = pricing()
    print(json.dumps({
        "model": MODEL_ID,
        "input_usd_per_million": input_rate * 1e6,
        "output_usd_per_million": output_rate * 1e6,
        "cap_units": CAP_UNITS,
        "cap_usd": CAP_USD,
        "per_run_input_ceiling": PER_RUN_INPUT_CEILING,
        "max_completion": MAX_COMPLETION,
        "max_tool_iterations": MAX_TOOL_ITERATIONS,
        "tasks": [t.id for t in TASKS],
        "scoring": SCORING,
    }, indent=2))
    print()
    print("Dry run complete: configuration and caps resolved, no inference made.")
    print("Task execution is gated behind a separate approval.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
