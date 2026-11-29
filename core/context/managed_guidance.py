"""Maintainer-managed guidance: one configured record, delivered when it applies.

A maintainer publishes a short instruction as an ordinary AgentDB record and maps
an **exact repository + task type** to that record's key. When a turn's scope
matches, the instruction rides the existing ephemeral context for that turn and
nothing else. This is deliberately not retrieval: there is no query, no ranking,
and no discovery — the mapping is configuration, and the record is named.

Why a configured key rather than a search
-----------------------------------------
The spec for the first slice is explicit: reuse current AgentDB records and APIs
for a known-record workflow, and defer query discovery. A lookup that cannot be
engineered makes a much stronger guarantee than one that can — the maintainer knows
which instruction applies, and the host asserts it rather than hoping a ranker
finds it.

Applicability is decided here, in the host
------------------------------------------
AgentGate resolves repository, task type and caller from trusted runtime state and
requires the record's own scope to match exactly. AgentDB enforces its read policy.
Both must agree before anything is delivered; anything else yields no guidance.

Withdrawal is data, not deletion-policy
---------------------------------------
A maintainer withdraws guidance by removing the mapping (or repointing it), which
happens on the next request because the selection is resolved every turn. An
archived or unreadable record also yields nothing. Guidance is never remembered
between turns: the resolved instruction is not written back into conversation
history, so a later scope switch or resume cannot replay a stale copy.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

#: Heading used when a managed instruction is injected. Short and imperative, so
#: the model treats it as a task instruction rather than reference material.
MANAGED_GUIDANCE_HEADING = "## Repository guidance for this task"

#: Key namespace reserved for maintainer-managed instructions.
#:
#: Records here reach the model through exactly one path — the configured
#: selection — so generic recall must never render them. The exclusion is by
#: namespace and is unconditional: gating it on "a selection matched" would let a
#: withdrawn or out-of-scope instruction arrive through recall instead, which is
#: the same instruction delivered by a path nobody configured.
GUIDANCE_KEY_PREFIX = "memory/guidance/"


@dataclass(frozen=True)
class ManagedGuidanceSelection:
    """One configured mapping entry: exact scope -> one record key."""

    repository_id: str
    task_type: str
    record_key: str

    def __post_init__(self) -> None:
        for name in ("repository_id", "task_type", "record_key"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"managed guidance {name} must be a non-empty string; got {value!r}"
                )


@dataclass(frozen=True)
class ResolvedScope:
    """The turn's applicability, as the host resolved it.

    Both fields are required for guidance to be considered at all. An unresolved
    scope is not "match anything" — it is "no guidance", because a maintainer's
    instruction is only meaningful for the repository and task it was written for.
    """

    repository_id: Optional[str]
    task_type: Optional[str]
    agent_id: Optional[str]

    @property
    def resolved(self) -> bool:
        return bool(self.repository_id and self.task_type)


def select_for(
    selections: tuple[ManagedGuidanceSelection, ...],
    scope: ResolvedScope,
) -> Optional[ManagedGuidanceSelection]:
    """The single selection whose scope matches exactly, or ``None``.

    Exact match on both fields: a missing or different repository or task type is
    not a match. More than one matching entry is ambiguous, and ambiguity yields
    nothing rather than an arbitrary choice — the maintainer configured a mapping
    that is supposed to be unambiguous.
    """
    if not scope.resolved:
        return None
    matches = [
        s for s in selections
        if s.repository_id == scope.repository_id and s.task_type == scope.task_type
    ]
    if len(matches) != 1:
        return None
    return matches[0]


def record_applies(record: Any, scope: ResolvedScope) -> bool:
    """True when the *record's own* scope matches the turn's, exactly.

    The mapping naming a key is not sufficient on its own: a record can be
    re-scoped after the mapping was written, and the instruction then belongs to a
    different repository or task. Both the mapping and the record must agree.
    """
    if record is None or getattr(record, "archived", False):
        return False
    if getattr(record, "repository_id", None) != scope.repository_id:
        return False
    if getattr(record, "task_type", None) != scope.task_type:
        return False
    return True


def instruction_text(record: Any) -> str:
    """The instruction as text, or ``""`` when there is nothing to send."""
    value = getattr(record, "value", None)
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    return text.strip()


@dataclass(frozen=True)
class ManagedGuidance:
    """The outcome of resolving guidance for one turn."""

    record_key: str
    text: str


def resolve_managed_guidance(
    *,
    selections: tuple[ManagedGuidanceSelection, ...],
    scope: ResolvedScope,
    select_unique: Any,
) -> Optional[ManagedGuidance]:
    """Resolve at most one instruction for this turn, or ``None``.

    ``select_unique(key, agent_id=...)`` is expected to be ``AgentDB.select_unique``
    — the sole live, readable record for the key, or ``None``. Passing a lookup that
    resolves uniqueness and the record together is what makes "the maintainer's
    record" well defined: a plain ``read()`` returns an arbitrary sibling when a
    repeat write has left several.

    Every failure mode in the spec lands on the same result, deliberately:
    unresolved scope, no mapping, an ambiguous mapping, a missing record, a scope
    mismatch, a denied read, or a withdrawal. A turn without applicable guidance
    is normal, so none of these is exceptional.
    """
    selection = select_for(selections, scope)
    if selection is None:
        return None

    try:
        # One authorized, committed lookup: the sole live record for the key that
        # this caller may read. ``None`` covers absent, ambiguous and denied, which
        # are the same answer to "is there exactly one record I may use here?".
        record = select_unique(selection.record_key, agent_id=scope.agent_id)
    except Exception:
        # A missing or older API, or any read failure: no guidance, no turn failure.
        return None

    if not record_applies(record, scope):
        return None

    text = instruction_text(record)
    if not text:
        return None
    return ManagedGuidance(record_key=selection.record_key, text=text)


def parse_selections(raw: str) -> tuple[ManagedGuidanceSelection, ...]:
    """Parse ``repository:task_type:record_key`` entries, comma separated.

    Example: ``komper:bug_fix:memory/guidance/komper/bug-fix``

    A malformed entry is skipped rather than aborting startup — guidance is
    optional, and a typo in one mapping should not stop the bot. The caller
    reports the skipped entries, the way ``ADDITIONAL_DIRS`` does.
    """
    selections: list[ManagedGuidanceSelection] = []
    for chunk in (raw or "").split(","):
        entry = chunk.strip()
        if not entry:
            continue
        parts = entry.split(":", 2)
        if len(parts) != 3 or not all(p.strip() for p in parts):
            continue
        repository_id, task_type, record_key = (p.strip() for p in parts)
        selections.append(ManagedGuidanceSelection(
            repository_id=repository_id, task_type=task_type, record_key=record_key,
        ))
    return tuple(selections)


def is_guidance_key(key: str) -> bool:
    """True for a key in the managed-guidance namespace."""
    return isinstance(key, str) and key.startswith(GUIDANCE_KEY_PREFIX)

def guidance_filtering_available(middleware: Any) -> bool:
    """Whether this middleware can be asked to exclude keys from injection.

    Requires the two surfaces the exclusion is built from: the rendering method
    that turns a retrieval result into the memory block, and the budget field it
    reads. Both are read-only dependencies; nothing about them is modified.
    """
    return hasattr(middleware, "_build_memory_context") and hasattr(
        middleware, "_resolved"
    )


def exclude_guidance_from_injection(middleware: Any) -> bool:
    """Stop generic recall from rendering records under ``memory/guidance/``.

    Applied to the middleware instance, so it affects this process only.

    **Exact prefix, not substring.** AgentDB's own exclusion list
    (``_INJECTION_EXCLUDED_KEY_PATTERNS``) is matched with ``pat in record.key``,
    which cannot express "starts with": adding ``memory/guidance/`` there would also
    drop an unrelated key that merely contains the text, and a shorter pattern such
    as ``/guidance/`` would drop ordinary keys like ``memory/team/guidance/migration``
    while still not pinning the namespace. So the exclusion is installed as a
    per-instance wrapper around the renderer, which tests ``record.key`` with
    :func:`is_guidance_key` — a real prefix check — before delegating.

    Filtering here, on the structured key and before any value is rendered, is what
    makes the exclusion reliable. A rendered block is text: a value may legitimately
    contain Markdown bullets, and any line-based filter has to guess where one
    record ends and the next begins — ``- Rollback: revert the migration`` reads
    exactly like the start of a new record, which truncated the managed instruction
    and leaked the rest of it.

    Returns ``True`` when the exclusion is in place, ``False`` when this middleware
    exposes no such surface, in which case the caller must not assume guidance is
    filtered.
    """
    if not guidance_filtering_available(middleware):
        return False
    if getattr(middleware, "_guidance_exclusion_installed", False):
        return True

    original = middleware._build_memory_context

    def _render_without_guidance(retrieval: Any) -> str:
        records = getattr(retrieval, "records", None)
        if not records:
            return original(retrieval)
        kept = [r for r in records if not is_guidance_key(getattr(r, "key", ""))]
        if len(kept) == len(records):
            return original(retrieval)
        # Render with the guidance records removed; everything else — ordering,
        # budget packing, headings — is the middleware's own behaviour.
        filtered = _copy_without(retrieval, kept)
        return original(filtered)

    try:
        middleware._build_memory_context = _render_without_guidance
        middleware._guidance_exclusion_installed = True
    except Exception:
        return False
    return True


def _copy_without(retrieval: Any, records: "list[Any]") -> Any:
    """A shallow copy of a RetrievalResult carrying only ``records``.

    Avoids mutating the caller's result, which is also returned to the host for
    inspection.
    """
    import copy as _copy

    try:
        clone = _copy.copy(retrieval)
        clone.records = records
        return clone
    except Exception:
        return retrieval


def managed_guidance_unavailable_reason(
    *, configured: bool, filtered: "bool | None", bound: bool,
    has_select_unique: bool = True,
) -> "str | None":
    """Why selected guidance cannot be delivered here, or ``None`` when it can.

    Reported so a runtime path where the feature is inactive can be stated rather
    than guessed at. Each reason names a distinct condition, checked in order:

    * ``"not configured"``    — no selection is configured on this process
    * ``"no select_unique"``  — AgentDB older than 0.9.0
    * ``"no key exclusion"``  — the middleware cannot exclude records from
      injection, so an instruction could reach the model through recall as well as
      through its configured selection
    * ``"no verified work item binding"`` — the host cannot establish which
      repository and task the current work item is for. **This is the state on the
      open-model runtime path.**
    """
    if not configured:
        return "not configured"
    if not has_select_unique:
        return "no select_unique"
    if filtered is not True:
        return "no key exclusion"
    if not bound:
        return "no verified work item binding"
    return None
