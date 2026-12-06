"""Prototype asset builders (research artifact, not production).

Moved out of ``core/memory/__init__.py`` by subtraction S2: nothing in the
runtime calls them. Q-07 removed automatic knowledge promotion, so these are a
contract prototype awaiting a consumer rather than a live code path.

They are retained here so the M01 contract work stays reviewable and so a future
consumer has a declared shape to build against. If a consumer appears, this
module is the thing to promote — not a new abstraction.
"""
from __future__ import annotations

from core.memory import (
    ENVIRONMENT_FACT,
    FILE_FACT,
    FAILURE_RECOVERY,
    MAX_ACTION_CHARS,
    MAX_TRIGGER_CHARS,
    TOOL_LESSON,
    EvidenceError,
    Observation,
    ParentAsset,
    _clip,
)

# Builders — one per asset kind. Extending coverage means adding one of these;
# there is no registry to modify and no event framework to satisfy.
# ---------------------------------------------------------------------------

def build_tool_lesson(observation: Observation, *, repository_id: str, task_type: str = "") -> ParentAsset:
    """A tool failed for a reason that will recur — say what to do instead."""
    if observation.evidence is None:
        raise EvidenceError("tool lesson requires an evidence reference")
    tool = observation.tool or "tool"
    reason = observation.failure_kind or observation.status or "failed"
    return ParentAsset(
        kind=TOOL_LESSON,
        trigger=_clip(f"{tool} fails with {reason} in this repository", MAX_TRIGGER_CHARS),
        action=_clip(
            f"Before calling {tool}, confirm the target exists and matches"
            f" ({reason}); read the current state first rather than assuming it",
            MAX_ACTION_CHARS,
        ),
        repository_id=repository_id,
        task_type=task_type,
        tool=tool,
        evidence=[observation.evidence],
    )


def build_failure_recovery(observation: Observation, *, repository_id: str, task_type: str = "") -> ParentAsset:
    """A command failed; record the recovery shape, not the narrative."""
    if observation.evidence is None:
        raise EvidenceError("failure recovery requires an evidence reference")
    tool = observation.tool or "Bash"
    reason = observation.failure_kind or "nonzero_exit"
    return ParentAsset(
        kind=FAILURE_RECOVERY,
        trigger=_clip(f"{tool} exits non-zero ({reason}) in this repository", MAX_TRIGGER_CHARS),
        action=_clip(
            "Re-run the failing step in isolation before retrying the chain;"
            " a chained command hides which step failed",
            MAX_ACTION_CHARS,
        ),
        repository_id=repository_id,
        task_type=task_type,
        tool=tool,
        evidence=[observation.evidence],
    )


def build_environment_fact(observation: Observation, *, repository_id: str, task_type: str = "") -> ParentAsset:
    """Something is absent from the environment; state it once per repository."""
    if observation.evidence is None:
        raise EvidenceError("environment fact requires an evidence reference")
    missing_util = str(observation.facts.get("missing_util") or observation.subject or "a command")
    return ParentAsset(
        kind=ENVIRONMENT_FACT,
        trigger=_clip(f"{missing_util} is not available in this environment", MAX_TRIGGER_CHARS),
        action=_clip(f"Use the repository's own tooling instead of {missing_util}", MAX_ACTION_CHARS),
        repository_id=repository_id,
        task_type=task_type,
        tool=observation.tool or "Bash",
        evidence=[observation.evidence],
    )


def build_file_fact(observation: Observation, *, repository_id: str, task_type: str = "") -> ParentAsset:
    """A file read failed; record the correct path scope for next time."""
    if observation.evidence is None:
        raise EvidenceError("file fact requires an evidence reference")
    return ParentAsset(
        kind=FILE_FACT,
        trigger=_clip(f"{observation.subject or 'a file'} is not readable as given", MAX_TRIGGER_CHARS),
        action=_clip(
            "Resolve the path against the session workspace before reading;"
            " use Glob to discover it when unknown",
            MAX_ACTION_CHARS,
        ),
        repository_id=repository_id,
        task_type=task_type,
        tool=observation.tool or "Read",
        evidence=[observation.evidence],
    )
