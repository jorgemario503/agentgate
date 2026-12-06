"""Parent memory assets derived from structured execution facts.

What this module is
-------------------
One small, deterministic producer of the **K** records SPEC-007 §4.1 defines:
a compact *reusable knowledge* asset with a scope, a trigger, an action and a
list of durable evidence references.

What it deliberately is not
---------------------------
* No model call, no inference, no embedding. Input is a structured observation;
  output is a JSON-safe dict.
* No generalized event bus. Adding instructions, files, skills or reflections
  means adding a *builder function*, not a framework (SPEC-007 DEC-910).
* No scoring, ranking or lifecycle. It builds a value and a key; the caller
  writes it through ``db.assets``, which is the neutral API.

Record classes (SPEC-007 §4.1)
------------------------------
``E`` execution evidence — the tool call + result, already in the archive.
``C`` agent claim        — the assistant's text, already in the archive.
``K`` reusable knowledge — what this module builds, referencing ``E``.

Evidence rule (AC-01)
---------------------
A K asset is only constructible when every evidence reference carries a
durable identity: a session id, a tool call id, and the archive message index
of the call's ``tool`` message. If any is missing, construction raises rather
than producing an asset nobody can trace. Nothing here truncates evidence —
the 1 KB target applies to the *summary* fields, and the references are kept
whole (DEC-909, AC-01).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Optional

#: Producer tag recorded on every asset, so a consumer can tell which code
#: wrote a record and when the contract changed.
PRODUCER = "agentgate.passive.v1"

#: Key namespace for K assets. A separate namespace keeps them out of
#: ``memory/episodic/`` and ``memory/compaction/`` families, so existing
#: recall filters cannot silently pick them up.
KNOWLEDGE_PREFIX = "memory/knowledge/"

#: Compactness target for the *summary* fields only (SPEC-007 Q-04). Evidence
#: references are never truncated.
MAX_TRIGGER_CHARS = 200
MAX_ACTION_CHARS = 200

#: Asset kinds. A closed set today; extending it is a one-line change.
TOOL_LESSON = "tool_lesson"
FAILURE_RECOVERY = "failure_recovery"
ENVIRONMENT_FACT = "environment_fact"
FILE_FACT = "file_fact"

_ASSET_KINDS = frozenset({TOOL_LESSON, FAILURE_RECOVERY, ENVIRONMENT_FACT, FILE_FACT})

#: A slug is ASCII, bounded, and never empty. Derived from the trigger so the
#: same observation produces the same key on every replay (AC-02).
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class EvidenceError(ValueError):
    """Raised when an asset would be stored without durable evidence (AC-01)."""


def _clip(text: str, limit: int) -> str:
    """Trim to ``limit`` on a word boundary. Never used for evidence."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit // 2 else cut).rstrip(" ,.;:")


def slugify(text: str, *, limit: int = 48) -> str:
    """A stable, filesystem-safe, collision-resistant key segment."""
    base = _SLUG_RE.sub("-", (text or "").lower()).strip("-")
    base = base[:limit].strip("-") or "asset"
    digest = hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:8]
    return f"{base}-{digest}"


@dataclass(frozen=True)
class EvidenceRef:
    """A durable pointer to one execution occurrence.

    Every field is required. ``message_index`` is the index of the ``tool``
    message in the persisted session history — a value that survives restart
    because ``JsonFileHistoryStore`` writes the message list whole, and
    survives compaction because CLM projects a *view* without rewriting the
    archive (``core/context/projection.py``).
    """

    session_id: str
    message_index: int
    tool_call_id: str
    artifact_id: str = ""

    def __post_init__(self) -> None:
        missing = [
            name for name in ("session_id", "tool_call_id")
            if not str(getattr(self, name) or "").strip()
        ]
        if missing:
            raise EvidenceError(
                f"evidence reference is missing {', '.join(missing)}; "
                "an asset without durable evidence must not be stored"
            )
        if not isinstance(self.message_index, int) or self.message_index < 0:
            raise EvidenceError(
                "evidence reference needs a non-negative archive message_index"
            )

    def as_dict(self) -> dict:
        body = {
            "session_id": self.session_id,
            "message_index": self.message_index,
            "tool_call_id": self.tool_call_id,
        }
        if self.artifact_id:
            body["artifact_id"] = self.artifact_id
        return body


@dataclass(frozen=True)
class Observation:
    """What one tool execution actually was, as structured facts.

    Built by the runner at the point the ``tool`` message is appended — never
    parsed back out of prose (SPEC-007 DEC-905).
    """

    tool: str
    status: str
    failure_kind: str = ""
    #: The defining argument of the call (command, file_path, pattern).
    subject: str = ""
    #: Free-form extra facts already known structurally (exit code, path).
    facts: dict = field(default_factory=dict)
    evidence: Optional[EvidenceRef] = None

    @property
    def failed(self) -> bool:
        """True when the execution produced a structured failure."""
        return self.status not in ("ok", "skipped", "", "text_only")


@dataclass(frozen=True)
class ParentAsset:
    """A K record: compact, scoped, and traceable to execution evidence."""

    kind: str
    trigger: str
    action: str
    repository_id: str
    task_type: str
    tool: str
    evidence: list

    def __post_init__(self) -> None:
        if self.kind not in _ASSET_KINDS:
            raise ValueError(f"unknown asset kind {self.kind!r}")
        if not self.evidence:
            raise EvidenceError("a parent asset requires at least one evidence reference")

    # -- keys -----------------------------------------------------------
    @property
    def slug(self) -> str:
        return slugify(f"{self.kind}:{self.tool}:{self.trigger}")

    def key(self) -> str:
        """Repository-scoped key (Q-02).

        ``db.assets.put`` is key-addressed, so re-observing the same condition
        in the same repository *replaces* rather than appends. Two occurrences
        stay distinct through the evidence list and, when the caller wants
        them, through an explicit ``relate()`` — not by duplicating the asset.
        """
        repo = slugify(self.repository_id, limit=32) if self.repository_id else "unscoped"
        return f"{KNOWLEDGE_PREFIX}{repo}/{self.kind}/{self.slug}"

    def value(self) -> dict:
        """The stored body. ``evidence`` is kept whole, never truncated."""
        return {
            "kind": self.kind,
            "trigger": self.trigger,
            "action": self.action,
            "scope": {
                "repository_id": self.repository_id or "",
                "task_type": self.task_type or "",
                "tool": self.tool,
            },
            "evidence": [e.as_dict() for e in self.evidence],
            "producer": PRODUCER,
        }

    def size(self) -> int:
        """Serialized size in bytes — the compactness measurement (Q-04)."""
        return len(json.dumps(self.value(), sort_keys=True).encode("utf-8"))


# ---------------------------------------------------------------------------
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
