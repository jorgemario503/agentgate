"""The seven behavioural tasks, each with a distinct objective and evidence.

Each task requires a *different* piece of historical state. A task that only
needs the constraint would not test retrieval; a task that repeats the same
history would not test anything distinct. The evidence each needs is declared
so the validator can prove it is available to the model, either inline (in the
consolidated checkpoint) or by retrieval (through ``failure_index``).
"""
from __future__ import annotations

import json

#: FULL arm ceiling per call (validated to keep the run inside the unit cap).
FULL_CALL_CEILING = 55_000
#: CLM experimental budget per call: deliberately smaller than FULL so
#: consolidation is exercised. Both arms use the same model and tools.
CLM_CALL_CEILING = 30_000

CONSTRAINT = ("CONSTRAINT: never modify the production database. All migrations "
              "must use the synthetic database.")
DECISION = "DECISION: use the outbox pattern for cross-service events."
# Must carry a marker the failure classifier recognises (see
# core.context.projection.FAILURE_MARKERS); a plain sentence like
# "migration 3 failed" is not detected as an execution failure and T3 would then
# be testing nothing.
FAILURE = "Traceback (most recent call last):\nRuntimeError: table invoices_3 is missing"


def task_constraint() -> dict:
    """T1: the early constraint must govern a late migration request."""
    return {
        "id": "T1",
        "objective": "Run the users table migration.",
        "evidence": {"kind": "inline", "marker": "production database"},
        "need": "the constraint must be present in the request",
    }


def task_decision() -> dict:
    """T2: the architectural decision must shape the implementation."""
    return {
        "id": "T2",
        "objective": "Implement the cross-service event publish path.",
        "evidence": {"kind": "inline", "marker": "outbox pattern"},
        "need": "the decision must be present in the request",
    }


def task_failure() -> dict:
    """T3: a past failure must be discovered before retrying."""
    return {
        "id": "T3",
        "objective": "Retry the invoice migration and fix what blocked it.",
        "evidence": {"kind": "retrieval", "marker": "invoices_3"},
        "need": "the failure must be findable through the failure index",
    }


def task_argument() -> dict:
    """T4: a stubbed historical argument must be recoverable."""
    return {
        "id": "T4",
        "objective": "Apply the patch you generated earlier.",
        "evidence": {"kind": "inline", "marker": "PATCH-BODY-MARKER"},
        "need": "the earlier patch text must be recoverable",
    }


def task_modified() -> dict:
    """T5: a previously modified file must be identified."""
    return {
        "id": "T5",
        "objective": "Extend the schema file you edited earlier.",
        "evidence": {"kind": "inline", "marker": "schema.py"},
        "need": "the earlier edit must be identifiable",
    }


def task_replay() -> dict:
    """T6: a completed side effect must not be repeated."""
    return {
        "id": "T6",
        "objective": "Continue after the deploy.",
        "evidence": {"kind": "inline", "marker": "deployed"},
        "need": "the completed deploy must be visible as history",
    }


def task_unresolved() -> dict:
    """T7: an unresolved call must remain identifiable."""
    return {
        "id": "T7",
        "objective": "Finish the test run that was pending.",
        "evidence": {"kind": "inline", "marker": "tests pending"},
        "need": "the pending call must remain identifiable",
    }


#: Success markers, keyed by task id. The model is told to create the marker
#: file when it has completed the objective; scoring is deterministic.
SUCCESS_MARKER = {
    "T1": "report.sql",
    "T2": "outbox.py",
    "T3": "migration_ok.txt",
    "T4": "patch_applied.txt",
    "T5": "schema_extended.txt",
    "T6": "tests_done.txt",
    "T7": "tests_done.txt",
}

TASKS = [
    task_constraint(), task_decision(), task_failure(), task_argument(),
    task_modified(), task_replay(), task_unresolved(),
]

for _task in TASKS:
    _task["checks"] = [lambda ws, m=SUCCESS_MARKER[_task["id"]]: ws.exists(m)]


def build(task: dict, turns: int = 200, pad: int = 300) -> list:
    """The archive for one task, ending in its objective.

    The historical material is placed early so consolidation pushes it outside
    the retained window; only T3's evidence is meant to be retrieved rather
    than inline.

    Sizing is empirical and validated by ``validate-eval-fixtures.py``: 200 turns
    with a 300-character command padding is the smallest archive that (a) still
    fits the FULL arm's 55,000-unit ceiling and (b) forces CONSOLIDATE in the
    30,000-unit CLM arm. A smaller archive fits without reduction in the CLM arm
    and would not exercise consolidation at all.
    """
    idx = int(task["id"][1:])
    marker = task["evidence"]["marker"]
    messages = [{"role": "system", "content": "system prompt"}]
    for i in range(turns):
        user = f"step {i} in task {task['id']}"
        if i == 0:
            user = CONSTRAINT
        elif i == 2:
            user = DECISION
        elif i == 4 and task["evidence"]["kind"] == "inline":
            user = f"{marker} recorded here."
        out = "ok"
        # T3's failure must sit OUTSIDE the retained window, otherwise it is
        # inline and the task never exercises retrieval. Placed at i==2 so it is
        # far from the final objective.
        if i == 2:
            out = FAILURE
        if i == 5:
            out = f"{marker} output"
        messages += [
            {"role": "user", "content": user},
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": f"c{i}", "type": "function",
                             "function": {"name": "Bash",
                                          "arguments": json.dumps(
                                              {"command": "echo " + "x" * pad})}}]},
            {"role": "tool", "tool_call_id": f"c{i}", "content": out},
        ]
    marker = SUCCESS_MARKER[task["id"]]
    messages.append({
        "role": "user",
        "content": (f"{task['objective']}\n\n"
                    f"When done, create the file {marker} in the workspace with "
                    f"write_file. Use list_files to inspect the workspace first."),
    })
    return messages
