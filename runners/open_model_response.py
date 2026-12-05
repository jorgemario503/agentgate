"""Shared reply checks for OpenAI-compatible runner completions.

Every check here runs *before* a runner publishes text or dispatches a tool
call, so a completion that cannot be trusted never reaches the user and never
mutates the session.
"""

import re
from collections import Counter

#: A loop has to repeat a unit at least this many times to count as sustained.
#: Two or three repetitions of a real sentence are normal emphasis; eight is not.
_MIN_REPEATS = 8

#: The repeated unit must be short enough to be a loop rather than a long,
#: legitimately repeated block (a paragraph of a template, say).
_MAX_UNIT_CHARS = 200

#: A reply shorter than this cannot be a *sustained* loop. Below it the model
#: has not produced enough text for repetition to mean it is stuck.
_MIN_LOOP_WORDS = 60

#: The repeated units must account for this share of the reply's words. A loop
#: runs away with the output; a report that repeats one marker does not.
_MIN_LOOP_SHARE = 0.5

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n\s*\n|\n")

#: A unit at or below this many words is a *marker* ("ok.", "PASS.", "done.")
#: rather than a sentence a model would loop on.
_MARKER_MAX_WORDS = 2

#: When markers above account for this share of the reply, the repetition is a
#: compact report (a checklist or status table), not a runaway. On the corpus in
#: tests/test_open_model_replies.py legitimate marker reports sit at 0.20-0.86
#: and loops cycling through short phrases sit at or below 0.50, so the line is
#: drawn between them.
_MAX_MARKER_SHARE = 0.7


def _repeated_marker_share(content: str) -> float:
    """Share of the reply's units taken up by repeated very short markers."""
    units = [u.strip().casefold() for u in _SENTENCE_SPLIT.split(content) if u.strip()]
    if not units:
        return 0.0
    counts = Counter(u for u in units if len(u.split()) <= _MARKER_MAX_WORDS)
    repeated = sum(c for c in counts.values() if c >= _MIN_REPEATS)
    return repeated / len(units)


def completion_error(
    finish_reason: str | None, content: object, *, has_tool_calls: bool,
) -> str | None:
    """Return an error before publishing text or dispatching incomplete tool calls."""
    if finish_reason == "length":
        return "The model reached its output limit before completing the reply."
    if not has_tool_calls:
        if not isinstance(content, str) or not content.strip():
            return "The model stopped without producing a final reply."
        if _has_repetitive_reply_tail(content):
            return "The model returned a reply that kept repeating itself."
    return None


def _has_repetitive_reply_tail(content: str) -> bool:
    """Detect a sustained loop of short prose in a final reply.

    The check measures how much of the reply is *repeated*, not how many
    distinct lines exist. A reply that is one sentence repeated 400 times is a
    loop even though it has exactly one distinct line; a 40-row report of
    distinct filenames is not a loop even though it has 40 lines.

    Both shapes of loop are caught:

    * one unit repeated many times ("Retrying now." x1000), and
    * a small set of units cycling (model prose often cycles through three or
      four trivially different sentences, so no single unit dominates).

    Fenced code is excluded from consideration entirely: a repeated log block
    inside a fence is data the user asked for, not a prose loop, and models
    legitimately paste repetitive output. A reply containing a fence is left
    alone for that reason.
    """
    if "```" in content or "~~~" in content:
        return False

    # A reply shorter than this cannot be a *sustained* loop: below it the model
    # has not produced enough text for repetition to mean it is stuck. Length is
    # measured in words, never in lines — a model looping on one unbroken
    # sentence emits a single "line" of thousands of words.
    if len(content.split()) < _MIN_LOOP_WORDS:
        return False

    if _repeated_marker_share(content) >= _MAX_MARKER_SHARE:
        # One short marker repeated over most of the reply ("ok." x60) restates
        # a compact fact across a report; it is not a model looping. A loop
        # produces open-ended text and cannot stay inside a couple of words.
        return False

    units = [
        unit.strip().casefold()
        for unit in _SENTENCE_SPLIT.split(content)
        if unit.strip()
    ]
    # Only short, sentence-like units can indicate a prose loop.
    candidates = [unit for unit in units if len(unit) <= _MAX_UNIT_CHARS and unit[0].isalpha()]
    if len(candidates) < _MIN_REPEATS:
        return False

    counts = Counter(candidates)
    total_words = len(content.split())
    if not total_words:
        return False

    # Words spent inside units that repeat at least _MIN_REPEATS times. Cycling
    # through a few phrases still means most of the reply is repetition.
    repeated_words = sum(
        count * len(unit.split())
        for unit, count in counts.items()
        if count >= _MIN_REPEATS
    )
    return repeated_words / total_words >= _MIN_LOOP_SHARE
