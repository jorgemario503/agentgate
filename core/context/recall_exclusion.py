"""Keys that must never reach the model through generic recall.

These namespaces are reserved for explicit delivery or inspection.

* ``memory/guidance/`` — a maintainer's instruction reaches the model through its
  configured selection, on the turn it applies to. Recalling it would deliver it on
  turns where its scope does not apply, and alongside the selection when it does.
* ``memory/compaction/summary/`` — a session handover note. It belongs to the session
  it describes, not to every future query: matching another session's summary by
  wording is exactly the cross-session leak the continuity work must prevent. The copy
  retained in the compacted transcript stays available, because that copy is bound to
  the session that produced it.
* ``memory/experience/`` — passive turn records reserved for inspection.
* ``memory/knowledge/`` — parent assets reserved for repository- and task-scoped discovery.

This module owns the list so the runners do not each assemble it, and so adding a
namespace is a one-line change with a test rather than a hunt through three files.

Exclusion is by **exact key prefix**, applied before a record's value is rendered.
AgentDB's older substring list cannot express a prefix — ``/guidance/`` would drop
``memory/team/guidance/migration`` — which is why this is passed through the separate
``exclude_key_prefixes`` option added in agentdatabase 0.10.0.
"""
from __future__ import annotations

import inspect
from typing import Any, Sequence

from core.memory import KNOWLEDGE_PREFIX
from core.memory.observe import EXPERIENCE_PREFIX

#: Maintainer-managed instructions. Delivered only through their configured selection.
GUIDANCE_KEY_PREFIX = "memory/guidance/"

#: Compaction handover notes. Bound to the session that wrote them; the retained copy
#: in the compacted transcript is what a resume should read.
COMPACTION_SUMMARY_KEY_PREFIX = "memory/compaction/summary/"

#: Every prefix generic recall must not render, in one place.
EXCLUDED_RECALL_PREFIXES: tuple[str, ...] = (
    GUIDANCE_KEY_PREFIX,
    COMPACTION_SUMMARY_KEY_PREFIX,
    EXPERIENCE_PREFIX,
    KNOWLEDGE_PREFIX,
)


def excluded_recall_prefixes() -> tuple[str, ...]:
    """The key prefixes generic recall must not render."""
    return EXCLUDED_RECALL_PREFIXES


def is_excluded_from_recall(key: Any, prefixes: Sequence[str] = EXCLUDED_RECALL_PREFIXES) -> bool:
    """True when ``key`` starts with one of ``prefixes``.

    A real prefix test, not a substring: ``memory/team/guidance/migration`` and
    ``memory/notes/compaction/summary/x`` are ordinary keys and must survive.
    """
    if not isinstance(key, str):
        return False
    return any(key.startswith(p) for p in prefixes)


def prefix_exclusion_supported(middleware: Any) -> bool:
    """Whether this AgentDB middleware accepts ``exclude_key_prefixes``.

    Accepts a class or an instance, so the capability can be checked before the
    middleware is constructed. agentdatabase 0.10.0 and later support it; an earlier
    release offers only the substring list, which cannot express a namespace boundary.
    """
    target = middleware if isinstance(middleware, type) else type(middleware)
    try:
        return "exclude_key_prefixes" in inspect.signature(target.__init__).parameters
    except (TypeError, ValueError):
        return False


def exclusion_is_active(middleware: Any) -> bool:
    """True when the middleware is actually configured to exclude every prefix.

    A check, not a mutation: the option is applied at construction, because applying it
    afterwards would run after a turn had already rendered its memory block.
    """
    if not prefix_exclusion_supported(middleware):
        return False
    configured = getattr(middleware, "excluded_key_prefixes", None)
    if configured is None:
        return False
    try:
        in_place = set(configured())
    except Exception:
        return False
    return all(p in in_place for p in EXCLUDED_RECALL_PREFIXES)


def middleware_kwargs(middleware: Any, *, include_guidance: bool = True) -> dict:
    """Constructor kwargs that install the exclusion, when the package supports it.

    ``include_guidance`` is False for runners where selected guidance is not
    delivered. The maintained-guidance policy is DeepInfra's (see #50); every runner
    that injects generic recall still excludes compaction summaries and passive
    turn experience records and scoped knowledge.
    """
    if not prefix_exclusion_supported(middleware):
        return {}
    prefixes = excluded_recall_prefixes()
    if not include_guidance:
        prefixes = tuple(prefix for prefix in prefixes if prefix != GUIDANCE_KEY_PREFIX)
    return {"exclude_key_prefixes": prefixes}


def summary_exclusion_is_active(middleware: Any) -> bool:
    """Whether the compaction-summary exclusion is in place on this middleware."""
    if not prefix_exclusion_supported(middleware):
        return False
    configured = getattr(middleware, "excluded_key_prefixes", None)
    if configured is None:
        return False
    try:
        return COMPACTION_SUMMARY_KEY_PREFIX in set(configured())
    except Exception:
        return False
