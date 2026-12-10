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

#: Operation identity is shared with the F3 repeat guard: the same question
#: ("is this the same attempt?") asked by two consumers, so one answer.
from core.tools.arguments import operation_identity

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
    "traceback",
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
    #: DEPRECATED and inert. Mandates are carried complete; there is no
    #: character-level abbreviation of mandatory content. Retained only so an
    #: existing construction site does not raise. Removing this field would be
    #: preferable once no caller sets it.
    mandate_preview_chars: int = 400
    #: Retained for backward compatibility of the policy object. Mandates are
    #: no longer capped inline: every applicable constraint is preserved and the
    #: budget gate rejects the request if the set cannot fit. A fixed inline
    #: count would reintroduce the silent-omission defect it was meant to fix.
    mandate_digest_entries: int = 20
    #: How many consolidated failures appear inline in the checkpoint digest.
    #: The rest stay reachable through the failure index, so this bounds the
    #: checkpoint without bounding discoverability.
    failure_digest_entries: int = 12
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
    #: References for every consolidated failure, including those not shown in
    #: the inline digest. Published by the caller as a retrieval surface so a
    #: model can discover an undisclosed historical failure. Never embedded in
    #: the request: it is the index, not the content.
    failure_index: list[str] = field(default_factory=list)
    #: (reference, abbreviated text) for every consolidated user message, so a
    #: constraint outside the inline digest stays reachable by query.
    mandate_records: list[tuple[str, str]] = field(default_factory=list)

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
    session_id: str = "",
    workspace_id: str = "",
) -> tuple[list[tuple[int, dict]], list[str]]:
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
        return pairs, [], []

    keep_from = len(pairs) - sum(
        len(g) for g in groups[-policy.consolidation_window_turns:]
    )
    older = pairs[:keep_from]
    newer = pairs[keep_from:]

    kept_older = [(i, m) for i, m in older if i in protected]
    collapsed = len(older) - len(kept_older)
    if collapsed <= 0:
        return pairs, [], []

    # Mandatory user turns are content, not provenance marks: keep their text
    # in the checkpoint so the constraint is *readable*, not merely referenced.
    #
    # Every mandate is preserved. An earlier version sliced this list to the
    # first 20, which silently discarded any constraint stated after the
    # twentieth turn — the precise failure the architecture exists to prevent,
    # reintroduced by the reduction mechanism itself. There is no cap here.
    #
    # No semantic classification is attempted either: deciding which user turns
    # are "real constraints" is a judgment this module cannot make
    # deterministically, and guessing wrong in the discarding direction is
    # unrecoverable. Preserving all of them is the conservative choice, and the
    # budget gate below rejects the request outright if the result cannot fit.
    mandates: list[str] = []
    mandate_pairs: list[tuple[str, str]] = []
    for index, message in kept_older:
        if message.get("role") != "user" or not isinstance(message.get("content"), str):
            continue
        if is_consolidation_checkpoint(message) or is_legacy_compaction_summary(message):
            continue
        text = str(message.get("content")).strip()
        if not text:
            continue
        reference = archive_ref(session_id, workspace_id, index)
        # Complete text, always. An earlier version abbreviated each mandate to
        # 400 characters, which preserved the *entry* while silently discarding
        # the requirement inside it — a rule stated at character 500 was never
        # delivered. Preserving every entry is not preserving every mandate's
        # content, and only the second is what the invariant requires.
        #
        # No character, line or length limit is applied here. The budget gate
        # absorbs the cost: if the complete mandatory set does not fit, the
        # request is refused rather than shortened.
        mandates.append(f"- [{reference}] {text}")
        mandate_pairs.append((reference, text))

    # Every mandate's COMPLETE text is preserved and referenced. The mandate
    # block therefore grows with the number of consolidated user messages; it is
    # NOT constant-sized, and an earlier comment claiming otherwise was wrong.
    #
    # Activated requests stay bounded because the budget gate refuses any
    # request the mandatory set cannot fit. Some histories must eventually be
    # rejected, and that refusal is the correct outcome rather than a silent
    # omission or an abbreviation. `mandate_index` carries all references for
    # on-demand retrieval, which complements — but never substitutes for —
    # active inclusion.
    mandate_index = [line.split("]", 1)[0].lstrip("- [").strip() for line in mandates]
    mandate_block = ""
    if mandates:
        # Every mandate goes into the outgoing context. There is no inline cap.
        #
        # An earlier version kept the newest 20 inline and referred the rest to
        # an index. That satisfied durability and discoverability but NOT the
        # mandatory-preservation invariant: an applicable constraint the model
        # was never told about is not a constraint the model can honour, and a
        # model cannot be relied on to search for a rule it does not know
        # exists. Ordering does not help either — dropping the OLDEST is wrong
        # precisely because old constraints are the ones most likely to be
        # long-standing policy.
        #
        # So preservation is total and the budget gate absorbs the cost: if the
        # full mandatory set cannot fit, `smallest_fitting_level` returns None
        # and the request is refused rather than silently narrowed. Bounded
        # context therefore means "bounded permitted requests", not "every
        # possible history is permitted".
        shown = mandates
        total = len(mandates)
        mandate_block = (
            "\nCarried forward from consolidated turns"
            f" ({total} message(s); each tagged with its archive reference):\n"
            + "\n".join(shown)
        )

    # Provenance-bearing protected messages (failures, decisions, edits) stay
    # as messages: their shape matters to the model.
    carried = [
        (i, m) for i, m in kept_older
        if not (m.get("role") == "user" and isinstance(m.get("content"), str))
    ]

    # Historical failures outside the retained window. Before this, a failure
    # older than the consolidation window vanished from the projection with no
    # reference and no way to ask for it: discoverable only by a model that
    # already knew which message held it, which it cannot. The digest below
    # keeps a bounded, referenced summary inline, and `failure_index` makes the
    # remainder reachable without prior knowledge.
    failure_digest, failure_index = _failure_digest(
        kept_older, policy=policy, session_id=session_id, workspace_id=workspace_id
    )

    stats.consolidated_turns += collapsed
    checkpoint = {
        "role": "user",
        "content": (
            f"[AgentGate checkpoint: {collapsed} archived message(s) from completed "
            f"turns are consolidated. The full record is preserved in the execution "
            f"archive and retrievable by reference. This is a structural marker, not "
            f"a summary of the work.]" + mandate_block + failure_digest
        ),
    }
    return [(-1, checkpoint)] + carried + newer, failure_index, mandate_pairs


def _failure_digest(
    kept_older: list[tuple[int, dict]],
    *,
    policy: ProjectionPolicy,
    session_id: str,
    workspace_id: str,
) -> tuple[str, list[str]]:
    """A bounded digest of consolidated failures, plus the full index.

    Two representations, deliberately different in size:

    * ``failure_digest`` goes inline in the checkpoint. It lists at most
      ``policy.failure_digest_entries`` failures, newest first, one line each:
      objective, reason, tool, status and archive reference.
    * ``failure_index`` is the complete list of references for every
      consolidated failure. It is **returned, not embedded** — the caller
      publishes it to a retrieval surface so a model can discover a failure it
      was never told about. Embedding it would make the checkpoint grow with the
      archive, which is the thing consolidation exists to prevent.

    A failure is recognized by the same marker test used for protection, so the
    digest and the protection set cannot disagree about what a failure is.
    """
    objective_by_call: dict[str, str] = {}
    tool_by_call: dict[str, str] = {}
    for _, message in kept_older:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            call_id = call.get("id")
            if not call_id:
                continue
            function = (call or {}).get("function") or {}
            tool_by_call[call_id] = str(function.get("name") or "tool")
            args = _parse_arguments(function.get("arguments"))
            objective_by_call[call_id] = intent_preview(args, 60)

    entries: list[tuple[str, str]] = []
    for index, message in kept_older:
        if not _is_failure_result(message):
            continue
        call_id = str(message.get("tool_call_id") or "")
        tool = tool_by_call.get(call_id, "tool")
        objective = objective_by_call.get(call_id, "")
        reason = _failure_reason(message)
        reference = archive_ref(session_id, workspace_id, index)
        parts = [f"{tool}"]
        if objective:
            parts.append(objective)
        parts.append(reason)
        parts.append(f"status=failed")
        line = "- " + " | ".join(parts) + f" | ref={reference}"
        entries.append((reference, line))

    index_refs = [reference for reference, _ in entries]
    if not entries:
        return "", []

    shown = entries[-policy.failure_digest_entries:]
    header = (
        f"\nConsolidated failures (showing {len(shown)} of {len(entries)}; "
        "all remain retrievable by reference):"
    )
    if len(entries) > len(shown):
        header += (
            f"\n{len(entries) - len(shown)} earlier failure(s) are not listed here; "
            "query the failure index rather than assuming they did not happen."
        )
    return header + "\n" + "\n".join(line for _, line in shown), index_refs


#: Markers that make a tool result a failure. Shared with the protection set so
#: the two cannot disagree.
def _failure_reason(message: dict, limit: int = 80) -> str:
    """The most informative line of a failure result, bounded.

    A bare ``Traceback (most recent call last):`` header carries no information
    about WHAT failed, so returning the first marker line makes every Python
    traceback look identical and undiscriminatable by the index. Prefer a
    substantive line: the exception message when there is one, otherwise the
    first line that is not merely a marker.
    """
    body = message.get("content")
    if not isinstance(body, str):
        return "failure"
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines:
        return "failure"

    # Prefer the line that states the actual error: the exception, or the
    # longest substantive line when no exception is present.
    for line in lines:
        lowered = line.lower()
        if any(tag in lowered for tag in ("error", "exception", "failed", "fatal")):
            return line[:limit]
    substantive = [line for line in lines
                   if not line.lower().startswith("traceback")]
    if substantive:
        return substantive[-1][:limit]
    return lines[-1][:limit]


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

    # Reuse structures computed once per inference. Grouping, protection and
    # failure classification do not depend on the reduction level, so deriving
    # them per trial was pure waste: selection tries up to five levels and
    # recovery may retry.
    prepared = prepared_for(messages)
    groups = prepared.groups
    protected = prepared.protected
    failure_index: list[str] = []
    mandate_records: list[tuple[str, str]] = []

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
        pairs, failure_index, mandate_records = _consolidate(
            pairs, policy=policy, protected=protected, stats=stats,
            session_id=session_id, workspace_id=workspace_id,
        )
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
        failure_index=failure_index,
        mandate_records=mandate_records,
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


# ---------------------------------------------------------------------------
# Failure discovery
# ---------------------------------------------------------------------------

@dataclass
class FailureRecord:
    """One consolidated failure, discoverable without its reference in advance."""

    reference: str
    tool: str
    objective: str
    reason: str
    resolved: bool

    def render(self) -> str:
        status = "resolved later" if self.resolved else "unresolved"
        parts = [f"ref={self.reference}", f"tool={self.tool}"]
        if self.objective:
            parts.append(f"objective={self.objective}")
        parts.append(f"reason={self.reason}")
        parts.append(f"status={status}")
        return "- " + " | ".join(parts)


class FailureIndex:
    """A bounded, queryable index of consolidated failures.

    The checkpoint digest shows only the newest few failures, because the
    checkpoint must not grow with the archive. That would leave older failures
    undiscoverable — visible to nobody and addressable by nobody, since a model
    cannot ask for a reference it does not know. This index closes that gap: it
    holds one short record per failure (not the failure bodies, which stay in
    the archive) and answers a free-text query.

    Deliberately not a memory system: it holds references into the existing
    archive and nothing else. AgentDB is untouched and remains the governed
    memory store.
    """

    #: Records kept for querying. Beyond this the oldest are dropped from the
    #: index; they remain in the archive but stop being discoverable by query.
    MAX_RECORDS = 256

    #: Mandates retained for querying. Bounded; older entries remain in the
    #: archive under their reference.
    MAX_MANDATE_RECORDS = 512

    def __init__(self, records: Optional[list[FailureRecord]] = None) -> None:
        self._records: list[FailureRecord] = list(records or [])
        self._mandates: dict[str, str] = {}

    def __len__(self) -> int:
        return len(self._records)

    @property
    def references(self) -> list[str]:
        return [r.reference for r in self._records]

    def add(self, record: FailureRecord) -> None:
        if record.reference in {r.reference for r in self._records}:
            return
        self._records.append(record)
        if len(self._records) > self.MAX_RECORDS:
            self._records = self._records[-self.MAX_RECORDS:]

    def extend(self, records: Iterable[FailureRecord]) -> None:
        for record in records:
            self.add(record)

    # --- mandates -------------------------------------------------------
    # Consolidated user messages are indexed here for the same reason failures
    # are: the inline digest is bounded so the checkpoint cannot grow with the
    # archive, and bounding it must not make an old constraint unreachable.
    # Records are (reference, text) pairs, text abbreviated for the index only.

    def add_mandates(self, pairs: Iterable[tuple[str, str]]) -> None:
        for reference, text in pairs:
            if reference in self._mandates:
                continue
            self._mandates[reference] = text
        # Bound the index itself; oldest entries fall out, and they remain in
        # the archive under their reference.
        if len(self._mandates) > self.MAX_MANDATE_RECORDS:
            keep = list(self._mandates.items())[-self.MAX_MANDATE_RECORDS:]
            self._mandates = dict(keep)

    def query_mandates(self, text: str = "", limit: int = 10) -> list[tuple[str, str]]:
        terms = [t.lower() for t in (text or "").split() if t]
        items = [
            (ref, body) for ref, body in self._mandates.items()
            if all(term in (body + " " + ref).lower() for term in terms)
        ]
        limit = max(1, min(int(limit or 10), 50))
        return items[-limit:]

    def render_mandates(self, text: str = "", limit: int = 10) -> str:
        matches = self.query_mandates(text, limit)
        if not matches:
            return (f"No carried user message matches {text!r}. "
                    f"{len(self._mandates)} are indexed; omit the query to list them.")
        header = f"{len(matches)} of {len(self._mandates)} carried user message(s)"
        if text:
            header += f" matching {text!r}"
        return header + " (newest last):\n" + "\n".join(
            f"- [{ref}] {body}" for ref, body in matches
        )

    def query(self, text: str = "", limit: int = 10) -> list[FailureRecord]:
        """Failures matching every whitespace-separated term, newest last.

        Matching is case-insensitive substring over the rendered record, which
        is intentionally crude: a deterministic substring test cannot invent a
        relevance judgement and cannot silently omit a match it was not sure
        about. No query returns the most recent failures.
        """
        terms = [t.lower() for t in (text or "").split() if t]
        matches = [
            r for r in self._records
            if all(term in r.render().lower() for term in terms)
        ]
        if not matches and terms:
            return []
        limit = max(1, min(int(limit or 10), 50))
        return matches[-limit:]

    def render(self, text: str = "", limit: int = 10) -> str:
        matches = self.query(text, limit)
        if not matches:
            if text:
                return (f"No recorded failures match {text!r}. "
                        f"{len(self._records)} failure(s) are known; omit the query "
                        f"to list the most recent.")
            return "No consolidated failures are recorded for this session."
        total = len(self._records)
        header = (f"{len(matches)} of {total} recorded failure(s)"
                  + (f" matching {text!r}" if text else "")
                  + " (newest last):")
        return header + "\n" + "\n".join(r.render() for r in matches)


def build_failure_records(
    messages: list[dict],
    *,
    session_id: str,
    workspace_id: str,
    limit: int = FailureIndex.MAX_RECORDS,
    executions=None,
) -> list[FailureRecord]:
    """Extract failure records from an archive, resolving their outcomes.

    A failure counts as resolved when a *later* tool call on the same tool and
    the same **operation** succeeded. This is a conservative rule: it can only
    ever mark a failure as resolved when a later identical attempt worked, so it
    never hides a failure that is still open.

    "Same operation" means the same tool name and the same canonicalised
    arguments — see :func:`operation_identity`. It deliberately is **not** the
    short ``objective`` preview shown to the model: that preview names one
    identifying argument (for ``Edit``, the file path), so two different edits
    to the same file would otherwise share an identity and a successful one
    would resolve a failed one that never actually worked. The preview stays as
    display text on the record.

    ``executions`` is an optional :class:`core.tools.arguments.ExecutionLog`.
    When it can answer for a tool result unambiguously (see
    ``ExecutionLog.outcome_kind``), its structured verdict is used instead of
    reading the result text. Otherwise classification falls back to the text
    markers, exactly as before — so an archive with no records, a handler that
    only returns text, or an ambiguous match all behave identically to today.
    """
    occurrences: dict[str, int] = {}

    def _operation_key(tool: str, args) -> str:
        return f"{tool}\x00{operation_identity(args)}"

    def _descriptor(function) -> tuple[str, str, str]:
        """(tool, display preview, operation key) for one tool_call."""
        function = function or {}
        name = str(function.get("name") or "tool")
        args = _parse_arguments(function.get("arguments"))
        return name, intent_preview(args, 60), _operation_key(name, args)

    # Pair each archived result with the call it actually answers.
    #
    # A call id is only unique within one assistant message; the archive spans
    # many, so a retained older result can share an id with a newer one. Keying
    # on the id alone let the *newer* call's arguments overwrite the older
    # call's, which attributed an old failure to a different operation and let a
    # newer success resolve it.
    #
    # Pairing is therefore **batch-local**: a result may only claim a call from
    # the assistant message that immediately precedes its own result group.
    # A transcript-wide queue got this wrong in the other direction — a call
    # announced and never answered in an older turn stayed in the queue and
    # claimed the result of a newer call that reused the id, so the newer
    # operation was attributed to the older call.
    #
    # A **user message closes the batch**. A user turn bounds a logical exchange:
    # a call left unanswered when the user speaks again belongs to a finished
    # turn, and a later result must not reach back across that boundary.
    #
    # One rule governs both consumers below. A result may use structured
    # execution evidence, or participate in failure resolution, **only if it
    # pairs with a call in its own batch**. An unmatched result:
    #   * uses the text classifier (the log cannot say which occurrence it is);
    #   * is reported as unresolved and unattributed if the text says failure;
    #   * never joins a resolution group, so it can neither resolve another
    #     unmatched failure nor be resolved by an unmatched success.
    # Unmatched results share no operation, so they must not share a key.
    resolved_by_call: dict[int, tuple[str, str, str]] = {}
    batch: list[dict] = []
    matched_index: set[int] = set()
    open_batch = False
    for index, message in enumerate(messages):
        role = message.get("role")
        if role in ("user", "system"):
            # A user turn ends the previous batch: nothing it announced can be
            # answered now.
            batch = []
            open_batch = False
            continue
        if role == "assistant":
            batch = list(message.get("tool_calls") or [])
            open_batch = bool(batch)
            continue
        if role != "tool":
            continue
        key = str(message.get("tool_call_id") or "")
        occurrences[key] = occurrences.get(key, 0) + 1
        claimed = None
        if open_batch:
            for position, call in enumerate(batch):
                if str((call or {}).get("id") or "") == key:
                    claimed = batch.pop(position)
                    break
        if claimed is not None:
            resolved_by_call[index] = _descriptor(claimed.get("function"))
            matched_index.add(index)
        else:
            # Unmatched: leave it unattributed, with a key that is unique to
            # this result so it cannot participate in any resolution group.
            resolved_by_call[index] = ("", "", f"\x00unattributed:{index}")

    # Position of each success, per operation key. A success resolves only
    # failures that appeared BEFORE it; an earlier success says nothing about a
    # later failure. This used to be a bare set, so a success at index 3 cleared
    # a failure at index 9 — marking an open failure resolved, which is the one
    # thing this rule promises never to do.
    successes: dict[str, list[int]] = {}
    pending: list[tuple[int, str, FailureRecord]] = []
    for index, message in enumerate(messages):
        if message.get("role") != "tool":
            continue
        call_id = str(message.get("tool_call_id") or "")
        tool, objective, op_key = resolved_by_call.get(
            index, ("", "", f"\x00unattributed:{index}"))
        matched = index in matched_index
        # The same pairing rule gates structured evidence: an unmatched result
        # cannot use the log, because the log answers by call id and the archive
        # does not establish that this record describes this occurrence. It
        # falls back to the text classifier, which reads the message itself.
        failed = _result_failed(
            message, executions if matched else None,
            occurrences=occurrences.get(call_id, 0),
        )
        if failed:
            pending.append((index, op_key, FailureRecord(
                reference=archive_ref(session_id, workspace_id, index),
                tool=tool,
                objective=objective,
                reason=_failure_reason(message),
                resolved=False,
            )))
        elif failed is False and matched:
            # Only a *matched* success may resolve: an unmatched one has no
            # operation to be the same as, so it can only belong to itself.
            successes.setdefault(op_key, []).append(index)

    records: list[FailureRecord] = []
    for index, op_key, record in pending:
        later = successes.get(op_key, ())
        record.resolved = any(success_index > index for success_index in later)
        records.append(record)

    return records[-limit:]


def _result_failed(message: dict, executions=None, *,
                   occurrences: Optional[int] = None) -> Optional[bool]:
    """Did this tool result fail? ``None`` when it counts as neither.

    Structured evidence wins when available; the text scan is the fallback. A
    skipped call yields ``None`` from the log, so it counts as neither a failure
    nor a success — it must not resolve an earlier failure. The fallback is
    *not* consulted for a skipped call: the skip text ("SKIPPED: …") contains no
    failure marker, so the text scan would read it as a success.
    """
    if executions is not None:
        kind = executions.outcome_kind(
            str(message.get("tool_call_id") or ""),
            transcript_occurrences=occurrences,
        )
        if kind == "failed":
            return True
        if kind == "ok":
            return False
        if kind == "skipped":
            return None
    return _is_failure_result(message)


# ---------------------------------------------------------------------------
# Deterministic context lifecycle
# ---------------------------------------------------------------------------

#: Context classes. Retention is decided by the harness from message provenance
#: and execution boundaries — never by asking the model what is still relevant.
#:
#: PERSISTENT  survives every reduction: the system prompt and every user turn.
#: ACTIVE      the current turn's own messages: kept verbatim until it completes.
#: HISTORICAL  a completed execution record (call plus matching result): eligible
#:             for consolidation the moment its turn is no longer the newest.
CLASS_PERSISTENT = "persistent"
CLASS_ACTIVE = "active"
CLASS_HISTORICAL = "historical"


def classify_context(messages: list[dict]) -> dict[int, str]:
    """Classify every archive message by lifecycle state.

    The rules are structural and inspectable:

    * ``system``/``user`` -> PERSISTENT. Unclassified user text is assumed to be
      an instruction, because a mistaken retirement is unrecoverable while a
      mistaken retention merely costs context.
    * messages belonging to the newest turn -> ACTIVE.
    * messages belonging to an earlier turn -> HISTORICAL, except an assistant
      message holding a *call that never resolved*, which stays ACTIVE: its
      completion is unknown, so it is not a completed record.
    * nothing is ever retired on the strength of age alone. Requirement
      retirement needs authoritative closure metadata, which no caller supplies
      yet; until one does, every user turn stays PERSISTENT.
    """
    if not messages:
        return {}

    groups = group_turns(messages)
    newest = len(groups) - 1 if groups else -1
    unresolved = _is_unresolved_tool_call(groups)

    classes: dict[int, str] = {}
    for position, group in enumerate(groups):
        for index, message in group:
            role = message.get("role")
            if role in ("system", "user"):
                classes[index] = CLASS_PERSISTENT
            elif index in unresolved:
                classes[index] = CLASS_ACTIVE
            elif position == newest:
                classes[index] = CLASS_ACTIVE
            else:
                classes[index] = CLASS_HISTORICAL
    return classes


def completed_execution_records(messages: list[dict]) -> set[int]:
    """Indices of execution records that are complete and safe to consolidate.

    A record is an assistant ``tool_calls`` message plus the ``tool`` messages
    that answer it. It is complete when every call id is answered, and it is
    eligible only when it no longer belongs to the newest turn — the current
    turn's traffic must stay verbatim so the model can act on what it just ran.
    """
    groups = group_turns(messages)
    if len(groups) < 2:
        return set()
    newest = len(groups) - 1
    answered = {
        message.get("tool_call_id")
        for group in groups for _, message in group
        if message.get("role") == "tool"
    }
    eligible: set[int] = set()
    for position, group in enumerate(groups):
        if position == newest:
            continue
        for index, message in group:
            calls = message.get("tool_calls") or []
            if calls and all(call.get("id") in answered for call in calls):
                eligible.add(index)
            elif message.get("role") == "tool":
                eligible.add(index)
    return eligible



@dataclass
class PreparedArchive:
    """Historical structures computed ONCE per logical inference.

    Reduction selection tries several levels and recovery may retry; each trial
    previously re-derived grouping, protection and failure classification for
    the entire archive. Those depend only on the archive, never on the level, so
    they are computed once here and reused.

    Invalidated by comparing the archive length and a cheap fingerprint of its
    tail: an append is detected, and any in-place edit of earlier messages
    changes the fingerprint. Conservative by construction — a mismatch simply
    recomputes.
    """

    messages: list
    groups: list
    protected: set
    failure_flags: list
    identity: tuple

    def is_stale_for(self, messages: list) -> bool:
        return _archive_identity(messages) != self.identity


def _archive_identity(messages: list) -> tuple:
    """Identity of an archive: (list id, length, content fingerprint).

    Staleness detection must be SOUND. Two weaker schemes were tried and both
    failed:

    * a tail hash — two archives can share a tail while differing elsewhere;
    * ``(id, len)`` — sound only if the archive is append-only, and it is not:
      content can be edited in place at the same length. A message rewritten to
      carry ``DECISION:`` was served from a stale snapshot and lost its
      protection, which is precisely the constraint-loss failure CLM exists to
      prevent.

    So the fingerprint covers the mutable content of every message: role, text
    and tool-call arguments. It is O(n) over the archive, but it replaces an
    O(n) re-derivation, so reuse is still a net saving — and correctness is not
    negotiable.
    """
    digest = hashlib.sha256()
    for message in messages:
        digest.update(str(message.get("role", "")).encode("utf-8", "replace"))
        digest.update(b"\x1f")
        content = message.get("content")
        if isinstance(content, str):
            digest.update(content.encode("utf-8", "replace"))
        elif content is not None:
            digest.update(str(content).encode("utf-8", "replace"))
        digest.update(b"\x1f")
        for call in message.get("tool_calls") or []:
            function = (call or {}).get("function") or {}
            digest.update(str(function.get("name", "")).encode("utf-8", "replace"))
            digest.update(str(function.get("arguments", "")).encode("utf-8", "replace"))
        digest.update(b"\x1e")
    return (id(messages), len(messages), digest.hexdigest())


def prepare_archive(messages: list) -> PreparedArchive:
    """Derive the level-independent structures for one archive."""
    groups = group_turns(messages)
    return PreparedArchive(
        messages=messages,
        groups=groups,
        protected=protected_indices(messages, groups),
        failure_flags=[_is_failure_result(m) for m in messages],
        identity=_archive_identity(messages),
    )


_prepared: Optional[PreparedArchive] = None


def prepared_for(messages: list) -> PreparedArchive:
    """Return a reusable prepared view of ``messages``, recomputing if stale."""
    global _prepared
    if _prepared is not None and not _prepared.is_stale_for(messages):
        return _prepared
    _prepared = prepare_archive(messages)
    return _prepared


def reset_prepared() -> None:
    """Drop cached state. Called at the start of each logical inference."""
    global _prepared
    _prepared = None
