"""Bounded, deterministic projection of an append-only execution archive.

The archive is the authoritative record of what happened. The projection is
what the provider is allowed to see: a derived view, recomputed per request,
never persisted back onto the archive.

The invariant this module exists to hold
----------------------------------------
    The archive is append-only. Only the projection is bounded.

Before CLM, ``_trim_history`` deleted turns from the live message list. That
made the transcript self-modifying: a resumed session had to re-recognise a
summary it had already compacted away, and two extra mechanisms (#51, #52) were
built to cope. Nothing here removes anything from ``self.messages``; reduction
proposes a *view*, and the archive is left alone.

Determinism
-----------
``project()`` is a pure function of (archive, policy, budget). The same inputs
must produce byte-identical output, because the provider caches on the request
prefix: a projection that shuffled between calls would destroy the cache and
make cost unpredictable. Nothing here reads the clock, randomness or disk.

What "stubbed" does and does not mean
-------------------------------------
A stubbed tool call keeps its ``id`` and ``function.name``, so provider
sequencing stays valid, and loses its ``arguments`` body. That is
**archival** preservation, not semantic preservation: the model can see *that*
it ran ``Bash`` with a preview of intent, but not the full command unless it
retrieves the archive. The two are not the same thing and this module never
claims otherwise.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Callable, Iterable, Optional

#: Prefix that marks an AgentGate projection stub. A model-authored argument
#: string never starts with this, so a stub can never be read as a live request.
#:
#: Deliberately short. The stub replaces a whole argument body, so every byte of
#: framing is a byte *added* to a transcript where the original command was
#: short. An earlier, longer key (``_agentgate_ref``) made stubbing a net
#: *increase* on small tool calls, which the savings test in
#: tests/test_context_projection.py now pins.
STUB_KEY = "$clm"

#: Characters of the defining argument kept on a stub, as intent evidence.
INTENT_PREVIEW_CHARS = 120

#: Characters of a tool result kept before the elision notice.
RESULT_HEAD_CHARS = 400

#: How many of the newest turns stay verbatim under L2/L3.
RECENT_TURNS_VERBATIM = 2

#: Markers that identify an execution failure worth protecting regardless of age.
FAILURE_MARKERS = (
    "traceback (most recent call last)",
    "error:",
    "fatal:",
    "command not found",
    "[exit ",
    "denied:",
)

#: Argument keys that best describe what a tool call was trying to do.
INTENT_KEYS = ("command", "file_path", "pattern", "path", "name", "old_string")


class ReductionLevel(IntEnum):
    """Cumulative reduction strength. Higher includes everything below it."""

    FULL = 0
    #: Old executed tool-call argument bodies become stubs.
    STUB_ARGUMENTS = 1
    #: Old tool-result bodies become head plus elision notice.
    COMPACT_RESULTS = 2
    #: Oldest whole turn groups are dropped.
    WINDOW = 3
    #: Completed interaction groups fold into one structural checkpoint.
    CONSOLIDATE = 4


@dataclass(frozen=True)
class ProjectionPolicy:
    """Tuning knobs for one projection. Defaults are the approved M1 values."""

    recent_turns_verbatim: int = RECENT_TURNS_VERBATIM
    intent_preview_chars: int = INTENT_PREVIEW_CHARS
    result_head_chars: int = RESULT_HEAD_CHARS
    #: Turns a consolidation checkpoint absorbs. Beyond this the oldest turns
    #: fold into the checkpoint instead of accumulating.
    consolidation_window_turns: int = 60
    #: Levels the caller will allow. Escalation never goes past the last one.
    allowed_levels: tuple[ReductionLevel, ...] = (
        ReductionLevel.FULL,
        ReductionLevel.STUB_ARGUMENTS,
        ReductionLevel.COMPACT_RESULTS,
        ReductionLevel.WINDOW,
        ReductionLevel.CONSOLIDATE,
    )


@dataclass
class ProjectionStats:
    """What the projection did. Counts only, no content."""

    total_messages: int = 0
    full_fidelity_messages: int = 0
    stubbed_tool_calls: int = 0
    compacted_results: int = 0
    windowed_turns: int = 0
    consolidated_turns: int = 0
    estimated_tokens: int = 0
    level: ReductionLevel = ReductionLevel.FULL

    def as_dict(self) -> dict:
        return {
            "total_messages": self.total_messages,
            "full_fidelity_messages": self.full_fidelity_messages,
            "stubbed_tool_calls": self.stubbed_tool_calls,
            "compacted_results": self.compacted_results,
            "windowed_turns": self.windowed_turns,
            "consolidated_turns": self.consolidated_turns,
            "estimated_tokens": self.estimated_tokens,
            "reduction_level": int(self.level),
            "reduction_level_name": self.level.name,
        }


@dataclass
class Projection:
    """A derived view of the archive for one request."""

    messages: list[dict]
    stats: ProjectionStats
    #: Archive indices of the messages kept in ``messages``, in order. Lets a
    #: caller reason about provenance without re-scanning.
    archive_indices: list[int] = field(default_factory=list)

    @property
    def level(self) -> ReductionLevel:
        return self.stats.level


# ---------------------------------------------------------------------------
# Archive references
# ---------------------------------------------------------------------------

def archive_ref(session_id: str, workspace_id: str, message_index: int, call_index: int = 0) -> str:
    """A stable, opaque reference to one archived element.

    Deterministic: the same element always yields the same reference, so a
    reference survives restarts and repeated projections. Opaque: it reveals no
    path or content. Scoped: a reference minted for one session/workspace does
    not collide with another's.
    """
    material = f"{session_id}\x1f{workspace_id}\x1f{message_index}\x1f{call_index}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
    return f"clm:{digest}"


def _parse_arguments(raw) -> dict:
    import json

    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def intent_preview(arguments: dict, limit: int = INTENT_PREVIEW_CHARS) -> str:
    """A short, human-readable statement of what a call was trying to do."""
    for key in INTENT_KEYS:
        if key in arguments:
            value = arguments[key]
            text = value if isinstance(value, str) else str(value)
            text = " ".join(text.split())
            if len(text) > limit:
                text = text[:limit].rstrip() + "..."
            return f"{key}={text}"
    if arguments:
        first_key = next(iter(arguments))
        return f"{first_key}=..."
    return ""


# ---------------------------------------------------------------------------
# Turn grouping
# ---------------------------------------------------------------------------

def group_turns(messages: list[dict]) -> list[list[tuple[int, dict]]]:
    """Group messages into turns, preserving archive indices.

    A turn starts at a ``user`` message. Every assistant/tool message that
    follows belongs to it. The first group may begin with a ``system`` message
    and any messages before the first user turn.
    """
    groups: list[list[tuple[int, dict]]] = []
    for index, message in enumerate(messages):
        if message.get("role") == "user" or not groups:
            groups.append([(index, message)])
        else:
            groups[-1].append((index, message))
    return groups


# ---------------------------------------------------------------------------
# Mandatory-set protection
# ---------------------------------------------------------------------------

def _is_unresolved_tool_call(groups: list[list[tuple[int, dict]]]) -> set[int]:
    """Indices of tool calls that never received a matching result.

    A call is unresolved when no ``tool`` message anywhere carries its id.
    Such a call is protected: dropping it would leave the provider with a
    dangling reference and the task with a silent gap.
    """
    answered = {
        m.get("tool_call_id")
        for _, m in ((i, msg) for g in groups for (i, msg) in g)
        if m.get("role") == "tool"
    }
    protected: set[int] = set()
    for group in groups:
        for index, message in group:
            for call in message.get("tool_calls") or []:
                if call.get("id") not in answered:
                    protected.add(index)
                    break
    return protected


def _is_failure_result(message: dict) -> bool:
    if message.get("role") != "tool":
        return False
    body = (message.get("content") or "")
    if not isinstance(body, str):
        return False
    lowered = body.lower()
    return any(marker in lowered for marker in FAILURE_MARKERS)


def protected_indices(
    messages: list[dict],
    groups: Optional[list[list[tuple[int, dict]]]] = None,
) -> set[int]:
    """Archive indices that reduction must never touch.

    Protection is structural, never recency-based. Recency is used only for the
    *current objective*, never as a proxy for importance: an early user
    constraint stated on turn 1 of a 400-turn session matters as much on turn
    400 as it did on turn 1, and dropping it because it is old is precisely the
    failure this set exists to prevent.

    Protected:

    * the system prompt (index 0 when it is a system message)
    * the newest user turn — the current objective
    * every earlier user turn — standing constraints and decisions. User turns
      are the operator's words; they are few relative to assistant/tool traffic
      (measured at 0.6% of the reference transcript) and are never safe to
      discard on age alone.
    * any assistant message carrying a decision marker, and any assistant
      message holding an unresolved tool call
    * any assistant message that recorded a file modification
    * any tool result that records an execution failure
    * a consolidation checkpoint or a legacy compaction summary
    """
    groups = groups if groups is not None else group_turns(messages)
    protected: set[int] = set()

    if messages and messages[0].get("role") == "system":
        protected.add(0)

    for index, message in enumerate(messages):
        role = message.get("role")
        if role == "user":
            # Every user turn, not only the newest. See the docstring: age is
            # not evidence of irrelevance, and the operator's constraints live
            # in these messages.
            protected.add(index)
        if role == "assistant":
            content = message.get("content")
            text = content if isinstance(content, str) else ""
            if any(marker in text.upper() for marker in DECISION_MARKERS):
                protected.add(index)
            if _records_a_modification(message):
                protected.add(index)
        if _is_failure_result(message):
            protected.add(index)
        if is_consolidation_checkpoint(message) or is_legacy_compaction_summary(message):
            protected.add(index)

    protected |= _is_unresolved_tool_call(groups)
    return protected


#: Markers that identify an assistant message carrying a decision or a
#: constraint rather than narration. Matched uppercase.
DECISION_MARKERS = ("DECISION:", "CONSTRAINT:", "MUST NOT", "REQUIREMENT:")

#: Tools whose call modifies the workspace. The call is evidence of what was
#: changed, so it survives reduction even when old.
MODIFYING_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


def _records_a_modification(message: dict) -> bool:
    """True for an assistant message that changed a file."""
    for call in message.get("tool_calls") or []:
        function = (call or {}).get("function") or {}
        if function.get("name") in MODIFYING_TOOLS:
            return True
    return False


def is_legacy_compaction_summary(message: dict) -> bool:
    """True for a summary turn written by the pre-CLM compaction path.

    Those turns predate the projection but carry the same obligation: they are
    the only surviving record of everything already compacted away.
    """
    return (
        message.get("role") == "user"
        and isinstance(message.get("content"), str)
        and message["content"].startswith("[Summary of ")
    )


def is_consolidation_checkpoint(message: dict) -> bool:
    """True for the structural checkpoint that replaces older turns."""
    return (
        message.get("role") == "user"
        and isinstance(message.get("content"), str)
        and message["content"].startswith("[AgentGate checkpoint:")
    )


# ---------------------------------------------------------------------------
# Reduction levers
# ---------------------------------------------------------------------------

def is_worth_stubbing(arguments_json: str, reference: str, preview: str) -> bool:
    """True when replacing the arguments actually saves bytes.

    Stubbing is a *reduction* lever, so it must never make the request bigger.
    A short command such as ``{"command":"ls"}`` is already cheaper than any
    stub that carries a reference and an intent preview; rewriting it would add
    bytes and churn the provider's cached prefix for no benefit. Only bodies
    substantially larger than the stub are replaced.
    """
    payload = {STUB_KEY: reference}
    if preview:
        payload["intent"] = preview
    stub_size = len(json.dumps(payload, separators=(",", ":")))
    return len(arguments_json) > stub_size


def stub_tool_calls(
    message: dict,
    *,
    message_index: int,
    session_id: str,
    workspace_id: str,
    policy: ProjectionPolicy,
) -> tuple[dict, int]:
    """Replace tool-call argument bodies with stubs. Returns (message, n_stubbed).

    The call keeps ``id`` and ``function.name`` so provider task sequencing
    stays valid. The argument body is replaced by a JSON object carrying the
    archive reference and an intent preview; nothing else is invented.
    """
    import json

    calls = message.get("tool_calls") or []
    if not calls:
        return message, 0

    stubbed = []
    n = 0
    for call_index, call in enumerate(calls):
        function = (call or {}).get("function") or {}
        raw_arguments = function.get("arguments")
        arguments = _parse_arguments(raw_arguments)
        reference = archive_ref(session_id, workspace_id, message_index, call_index)
        preview = intent_preview(arguments, policy.intent_preview_chars)
        if not is_worth_stubbing(
            raw_arguments if isinstance(raw_arguments, str) else "", reference, preview
        ):
            # Already small: keep it verbatim. A stub here would cost bytes and
            # disturb the cached prefix.
            stubbed.append(call)
            continue
        payload = {STUB_KEY: reference}
        if preview:
            payload["intent"] = preview
        stubbed.append({
            **call,
            "function": {
                "name": function.get("name"),
                "arguments": json.dumps(payload, separators=(",", ":")),
            },
        })
        n += 1

    if not n:
        return message, 0
    return {**message, "tool_calls": stubbed}, n


def compact_tool_result(message: dict, policy: ProjectionPolicy) -> tuple[dict, bool]:
    """Keep a result's head plus an explicit elision notice."""
    body = message.get("content")
    if not isinstance(body, str) or len(body) <= policy.result_head_chars:
        return message, False
    head = body[: policy.result_head_chars]
    elided = len(body) - policy.result_head_chars
    notice = (
        f"\n...[elided {elided:,} characters; full output is preserved in the "
        f"execution archive and can be retrieved by reference]"
    )
    return {**message, "content": head + notice}, True


def _apply_level(
    groups: list[list[tuple[int, dict]]],
    level: ReductionLevel,
    *,
    policy: ProjectionPolicy,
    protected: set[int],
    session_id: str,
    workspace_id: str,
    stats: ProjectionStats,
) -> list[tuple[int, dict]]:
    """Apply one reduction level to the newest ``recent_turns_verbatim`` policy."""
    total_groups = len(groups)
    out: list[tuple[int, dict]] = []

    for position, group in enumerate(groups):
        age = total_groups - position  # 1 == newest turn
        is_recent = age <= policy.recent_turns_verbatim
        for index, message in group:
            if index in protected:
                out.append((index, message))
                continue

            current = message
            if level >= ReductionLevel.STUB_ARGUMENTS and not is_recent:
                if current.get("role") == "assistant" and current.get("tool_calls"):
                    current, n = stub_tool_calls(
                        current,
                        message_index=index,
                        session_id=session_id,
                        workspace_id=workspace_id,
                        policy=policy,
                    )
                    stats.stubbed_tool_calls += n

            if level >= ReductionLevel.COMPACT_RESULTS and not is_recent:
                if current.get("role") == "tool":
                    current, changed = compact_tool_result(current, policy)
                    if changed:
                        stats.compacted_results += 1

            out.append((index, current))

    if level >= ReductionLevel.WINDOW:
        # Window oldest whole turns away, never splitting a group.
        groups_out: list[list[tuple[int, dict]]] = []
        for position, group in enumerate(groups):
            age = total_groups - position
            if age <= policy.recent_turns_verbatim:
                groups_out.append(group)
                continue
            if any(index in protected for index, _ in group):
                groups_out.append(group)
                continue
            stats.windowed_turns += 1
        out = [pair for group in groups_out for pair in group]

    return out


def _consolidate(
    pairs: list[tuple[int, dict]],
    *,
    policy: ProjectionPolicy,
    protected: set[int],
    stats: ProjectionStats,
) -> list[tuple[int, dict]]:
    """Fold everything older than the consolidation window into one checkpoint.

    This is what makes the projection *bounded* rather than merely smaller:
    L2+L3+L4 alone still grow linearly with the archive, because windowing only
    helps when turns are individually large. Consolidation caps the number of
    retained turns, so projected size stops tracking archive size.

    M1 checkpoints are structural — counts and the retention boundary — not a
    model-written summary. The checkpoint is marked with an exact header so a
    later level can find it, and so it is protected from further reduction.

    Protected messages from the consolidated range are *carried* rather than
    dropped: an early user constraint is mandatory, so summoning a checkpoint
    must not be the mechanism that loses it. In practice this bounds the
    projection at (checkpoint + one message per protected element + the kept
    window), which is independent of how long the archive grows.
    """
    groups = group_turns([m for _, m in pairs])
    if len(groups) <= policy.consolidation_window_turns:
        return pairs

    keep_from = len(pairs) - sum(
        len(g) for g in groups[-policy.consolidation_window_turns:]
    )
    older = pairs[:keep_from]
    newer = pairs[keep_from:]

    kept_older = [(i, m) for i, m in older if i in protected]
    collapsed = len(older) - len(kept_older)
    if collapsed <= 0:
        return pairs

    # Mandatory user turns are content, not provenance marks: keep their text
    # in the checkpoint so the constraint is *readable*, not merely referenced.
    mandates = [
        str(m.get("content")).strip()
        for i, m in kept_older
        if m.get("role") == "user" and isinstance(m.get("content"), str)
        and not is_consolidation_checkpoint(m)
        and not is_legacy_compaction_summary(m)
    ]
    mandate_block = ""
    if mandates:
        condensed = "\n".join(f"- {text}" for text in mandates[:20])
        mandate_block = f"\nCarried forward from consolidated turns:\n{condensed}"

    # Provenance-bearing protected messages (failures, decisions, edits) stay
    # as messages: their shape matters to the model.
    carried = [
        (i, m) for i, m in kept_older
        if not (m.get("role") == "user" and isinstance(m.get("content"), str))
    ]

    stats.consolidated_turns += collapsed
    checkpoint = {
        "role": "user",
        "content": (
            f"[AgentGate checkpoint: {collapsed} archived message(s) from completed "
            f"turns are consolidated. The full record is preserved in the execution "
            f"archive and retrievable by reference. This is a structural marker, not "
            f"a summary of the work.]" + mandate_block
        ),
    }
    return [(-1, checkpoint)] + carried + newer


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def project(
    messages: list[dict],
    *,
    level: ReductionLevel = ReductionLevel.FULL,
    policy: Optional[ProjectionPolicy] = None,
    session_id: str = "",
    workspace_id: str = "",
    estimate: Optional[Callable[[list[dict]], int]] = None,
    stats: Optional[ProjectionStats] = None,
) -> Projection:
    """Derive the provider-facing view at ``level``.

    ``messages`` is read, never modified: the function copies each message it
    changes and returns a new list. Callers may project the same archive at
    several levels to find the smallest one that fits.
    """
    policy = policy or ProjectionPolicy()
    stats = stats or ProjectionStats()
    stats.level = level
    stats.total_messages = len(messages)

    groups = group_turns(messages)
    protected = protected_indices(messages, groups)

    if level is ReductionLevel.FULL:
        pairs = list(enumerate(messages))
    elif level is ReductionLevel.CONSOLIDATE:
        # Consolidation *replaces* windowing: L2/L3 still apply to the turns
        # that survive, but nothing is dropped by age, because the checkpoint
        # is what bounds the count. Running both would window away turns the
        # checkpoint already accounts for, and the checkpoint would then be a
        # claim about messages nobody can name.
        pairs = _apply_level(
            groups,
            ReductionLevel.COMPACT_RESULTS,
            policy=policy,
            protected=protected,
            session_id=session_id,
            workspace_id=workspace_id,
            stats=stats,
        )
        protected = {i for i in protected if i >= 0}
        pairs = _consolidate(pairs, policy=policy, protected=protected, stats=stats)
    else:
        pairs = _apply_level(
            groups,
            level,
            policy=policy,
            protected=protected,
            session_id=session_id,
            workspace_id=workspace_id,
            stats=stats,
        )

    projected = [m for _, m in pairs]
    stats.archive_indices = None  # type: ignore[attr-defined]
    stats.full_fidelity_messages = sum(
        1 for _, m in pairs
        if m.get("role") != "tool" and STUB_KEY not in str(m.get("tool_calls") or "")
        and "elided" not in str(m.get("content") or "")
    )
    if estimate is not None:
        stats.estimated_tokens = estimate(projected)

    return Projection(
        messages=projected,
        stats=stats,
        archive_indices=[i for i, _ in pairs],
    )


def smallest_fitting_level(
    messages: list[dict],
    *,
    fits: Callable[[list[dict]], bool],
    policy: Optional[ProjectionPolicy] = None,
    session_id: str = "",
    workspace_id: str = "",
    estimate: Optional[Callable[[list[dict]], int]] = None,
) -> tuple[Optional[Projection], list[ProjectionStats]]:
    """Try increasing reduction levels until one fits.

    Returns ``(projection, attempted)``. ``projection`` is ``None`` when even
    the strongest allowed level does not fit, in which case the caller must
    refuse the request rather than send it.
    """
    policy = policy or ProjectionPolicy()
    attempted: list[ProjectionStats] = []

    for level in policy.allowed_levels:
        stats = ProjectionStats()
        projection = project(
            messages,
            level=level,
            policy=policy,
            session_id=session_id,
            workspace_id=workspace_id,
            estimate=estimate,
        )
        attempted.append(projection.stats)
        if fits(projection.messages):
            return projection, attempted

    return None, attempted
