"""Deterministic derivation of parent assets from archived execution.

Read-only by construction: nothing here opens a database, calls a model, or
writes a file. It replays a session archive and yields the observations a
passive hook *would* have emitted, so coverage can be measured before the hook
exists (SPEC-007 M01, AC-05).

The derivation deliberately mirrors what the runner knows at execution time:

* the tool name and its defining argument come from the assistant ``tool_calls``
  entry — not from the reply text (DEC-905);
* the status comes from the ``tool`` message that answers it, paired by
  ``tool_call_id`` — the same key the runner uses;
* the message index is the index of that ``tool`` message in the persisted
  history, which is the durable position used by ``EvidenceRef``.

When a ``tool`` message carries no structured status (older archives predate
the M2 execution record), the status is inferred from a *narrow* marker set and
the observation is tagged ``inferred=True``. That tag is what separates a
measured derivation from a guess in the coverage report.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from core.memory import EvidenceRef, Observation

#: Failure markers narrow enough that a successful command echoing the word
#: "error" does not match. Mirrors the assessment's *strict* count (§13.2).
_MARKERS = (
    # Most specific first: ``missing_util`` names the absent command, which the
    # generic ``command_not_found`` would otherwise swallow.
    ("missing_util", re.compile(r"(?:^|\s)(?:sh|bash|/bin/sh|/bin/bash): ([\w.+-]+): command not found")),
    ("command_not_found", re.compile(r"command not found")),
    ("no_such_file", re.compile(r"No such file or directory")),
    ("old_string_missing", re.compile(r"old_string not found")),
    ("python_traceback", re.compile(r"Traceback \(most recent call last\)")),
    ("pkg_script_fail", re.compile(r"ERR_PNPM|ELIFECYCLE")),
    ("nonzero_exit", re.compile(r"\[exit [1-9]\d*\]")),
)

#: Argument keys that best describe what a call was trying to do.
_SUBJECT_KEYS = ("command", "file_path", "pattern", "path", "name")


@dataclass(frozen=True)
class DerivedObservation:
    """A reconstructed observation plus the provenance of its status."""

    observation: Observation
    inferred: bool
    tool_call_id: str
    message_index: int


def classify_result(text: str) -> Optional[str]:
    """Return a failure kind for ``text``, or ``None`` when nothing matches."""
    for kind, pattern in _MARKERS:
        if pattern.search(text):
            return kind
    return None


def _subject(args: dict) -> str:
    for key in _SUBJECT_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def derive_observations(
    messages: list[dict],
    *,
    session_id: str,
    artifact_ids: Optional[dict] = None,
) -> Iterable[DerivedObservation]:
    """Yield one observation per answered tool call, in archive order."""
    calls: dict[str, tuple[str, dict]] = {}
    for message in messages:
        role = message.get("role")
        if role == "assistant":
            for call in message.get("tool_calls") or []:
                fn = call.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except (TypeError, ValueError):
                    args = {}
                calls[call.get("id")] = (fn.get("name") or "?", args if isinstance(args, dict) else {})
            continue
        if role != "tool":
            continue
        call_id = message.get("tool_call_id")
        if not call_id or call_id not in calls:
            continue
        tool, args = calls[call_id]
        text = str(message.get("content") or "")
        kind = classify_result(text)
        index = messages.index(message)
        facts: dict = {}
        if kind == "missing_util":
            for marker_kind, pattern in _MARKERS:
                if marker_kind == "missing_util":
                    match = pattern.search(text)
                    facts["missing_util"] = match.group(1) if match else ""
                    break
        evidence = EvidenceRef(
            session_id=session_id,
            message_index=index,
            tool_call_id=call_id,
            artifact_id=str((artifact_ids or {}).get(call_id) or ""),
        )
        yield DerivedObservation(
            observation=Observation(
                tool=tool,
                status="failed" if kind else "ok",
                failure_kind=kind or "",
                subject=_subject(args),
                facts=facts,
                evidence=evidence,
            ),
            inferred=True,  # archives predate the structured execution record
            tool_call_id=call_id,
            message_index=index,
        )


def load_archive(path: str | Path) -> list[dict]:
    """Read one persisted history file. Returns [] on any problem."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []
