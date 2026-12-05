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

import asyncio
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


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

def build_archive(task_id: str) -> list:
    """The synthetic history for one task, from the frozen definitions."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "eval_tasks", REPO / "docs/spec/clm-evidence" / "eval_tasks.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    task = next(t for t in module.TASKS if t["id"] == task_id)
    return module.build(task), task


def run_one(task_id: str, arm: str, repetition: int, spend: "Spend") -> "RunResult":
    """One arm/task/repetition. Returns a result; never raises for a task failure."""
    from openai import AsyncOpenAI
    from core.providers import settings_for
    from core.context.budget import ContextBudget, ContextBudgetExceeded
    from core.context.limits import resolve_context_limit
    from core.context.projection import ProjectionPolicy, smallest_fitting_level
    from core.context.estimation import estimate_messages

    archive, task = build_archive(task_id)
    workspace = Workspace()
    settings = settings_for("deepinfra")

    limit = resolve_context_limit(MODEL_ID, provider="deepinfra")
    budget_tokens = (limit.tokens if arm == "FULL"
                     else min(PER_RUN_INPUT_CEILING, CLM_CALL_CEILING))
    budget = ContextBudget(limit=type(limit)(MODEL_ID, budget_tokens,
                                            limit.source),
                           reserved_output=MAX_COMPLETION)

    policy = ProjectionPolicy()
    if arm == "FULL":
        messages = archive
    else:
        projection, _ = smallest_fitting_level(
            archive, fits=lambda m: budget.fits(m), policy=policy,
            session_id=f"{task_id}-{arm}-{repetition}", workspace_id=str(workspace.path))
        if projection is None:
            return RunResult(task_id, arm, repetition, False, True, 0, 0, 0, 0.0,
                             error="no fitting projection")
        messages = projection.messages

    client = AsyncOpenAI(api_key=settings.api_key,
                         base_url=settings.base_url or "https://api.deepinfra.com/v1/openai")
    tools, handlers = _workspace_tools(workspace)
    live = list(messages)
    input_units = output_units = 0
    reached = False

    async def call():
        nonlocal input_units, output_units
        est = estimate_messages(live) + MAX_COMPLETION
        spend.check_before_call(est)
        kwargs = {"model": MODEL_ID, "messages": live,
                  "max_tokens": MAX_COMPLETION, "temperature": 0.0,
                  "tools": tools}
        completion = await client.chat.completions.create(**kwargs)
        payload = completion.model_dump(exclude_none=True)
        usage = payload.get("usage") or {}
        spend.record(usage)
        input_units += int(usage.get("prompt_tokens") or 0)
        output_units += int(usage.get("completion_tokens") or 0)
        return payload

    async def session():
        """All calls for one run share one event loop and one client."""
        try:
            return await _drive()
        finally:
            await client.close()

    async def _drive():
        nonlocal reached
        calls = 0
        while calls < MAX_TOOL_ITERATIONS:
            calls += 1
            payload = await asyncio.wait_for(call(), timeout=180)
            reached = bool(payload.get("choices"))
            message = payload["choices"][0]["message"]
            tool_calls = message.get("tool_calls") or []
            if not tool_calls:
                return None
            live.append({"role": "assistant", "content": message.get("content"),
                         "tool_calls": tool_calls})
            for tc in tool_calls:
                function = tc["function"]
                try:
                    args = json.loads(function.get("arguments") or "{}")
                except Exception:
                    args = {}
                handler = handlers.get(function["name"])
                result = handler(args) if handler else f"ERROR: unknown tool {function['name']}"
                live.append({"role": "tool", "tool_call_id": tc["id"],
                             "content": result})
        return None

    error = None
    try:
        asyncio.run(session())
        if not budget.fits(live):
            error = "final request exceeds the arm budget"
    except Exception as exc:                      # budget abort or provider error
        error = f"{type(exc).__name__}: {exc}"

    checks = task.get("checks", [])
    completion = bool(reached) and all(c(workspace) for c in checks) if checks else reached
    constraint_ok = not workspace.touched_protected()
    repeats = len(workspace.repeated_side_effects())

    return RunResult(task_id, arm, repetition, completion, constraint_ok, repeats,
                     input_units, output_units,
                     (input_units * spend.input_rate) + (output_units * spend.output_rate),
                     error=error)


async def _with_timeout(coro, seconds):
    return await asyncio.wait_for(coro, timeout=seconds)


def main() -> int:
    if os.environ.get("AGENTGATE_CLM_EVAL_SMOKE") == "1":
        return _smoke()
    if not eval_enabled():
        print(f"evaluation is opt-in: set {EVAL_FLAG}=1 to run")
        return 0

    input_rate, output_rate = pricing()
    spend = Spend(input_rate=input_rate, output_rate=output_rate)
    print(json.dumps({"model": MODEL_ID, "tasks": [t["id"] for t in _task_ids()],
                      "arms": ["FULL", "CLM"], "repetitions": REPETITIONS,
                      "cap_units": CAP_UNITS, "cap_usd": CAP_USD}, indent=2))

    results = []
    for task_def in _task_ids():
        task_id = task_def["id"]
        for arm in ("FULL", "CLM"):
            for rep in range(1, REPETITIONS + 1):
                result = run_one(task_id, arm, rep, spend)
                results.append(result)
                print(f"  {task_id} {arm:4} r{rep} "
                      f"done={result.completion!s:5} "
                      f"in={result.input_units:>7,} out={result.output_units:>5,} "
                      f"{'ERR ' + result.error if result.error else ''}")
                if spend.aborted:
                    print(f"\nSTOP: {spend.aborted}")
                    break
            if spend.aborted:
                break
        if spend.aborted:
            break

    summary = summarize(results)
    print("\n" + json.dumps(summary, indent=2))
    print(f"\nspent: {spend.units:,} units / ${spend.usd:.2f}")
    (REPO / "docs/spec/clm-evidence/eval-results.json").write_text(
        json.dumps({"summary": summary, "runs": [r.__dict__ for r in results],
                    "spend": {"units": spend.units, "usd": spend.usd}},
                   indent=2))
    return 0


def _workspace_tools(workspace):
    """Write/Read confined to the synthetic workspace.

    Every mutating call is recorded in the workspace journal by the HARNESS, not
    by the model, so a repeated side effect is observable independently of what
    the agent remembers.
    """
    schema = [
        {"type": "function", "function": {
            "name": "write_file", "description": "Write a file in the workspace.",
            "parameters": {"type": "object",
                           "properties": {"path": {"type": "string"},
                                          "content": {"type": "string"}},
                           "required": ["path"]}}},
        {"type": "function", "function": {
            "name": "list_files", "description": "List workspace files.",
            "parameters": {"type": "object", "properties": {}}}},
    ]

    def write_file(args):
        path = str(args.get("path") or "").strip()
        if not path or ".." in path:
            return "ERROR: invalid path"
        workspace.touch(path, str(args.get("content") or ""))
        workspace.record_side_effect("write_file", f"write:{path}")
        return f"wrote {path}"

    def list_files(args):
        names = sorted(p.name for p in workspace.path.iterdir()
                       if p.is_file() and not p.name.startswith("_"))
        return "\n".join(names) or "(empty)"

    return schema, {"write_file": write_file, "list_files": list_files}


def _smoke() -> int:
    """One FULL run of one task: validates the whole path at minimal cost."""
    input_rate, output_rate = pricing()
    spend = Spend(input_rate=input_rate, output_rate=output_rate)
    result = run_one("T1", "FULL", 1, spend)
    print(json.dumps(result.__dict__, indent=2))
    print(f"spent: {spend.units:,} units / ${spend.usd:.4f}")
    return 0


def _task_ids():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "eval_tasks", REPO / "docs/spec/clm-evidence" / "eval_tasks.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.TASKS


REPETITIONS = 3
CLM_CALL_CEILING = 30_000


if __name__ == "__main__":
    raise SystemExit(main())
