"""Shared reply checks for OpenAI-compatible runner completions.

Every check here runs *before* a runner publishes text or dispatches a tool
call, so a completion that cannot be trusted never reaches the user and never
mutates the session.
"""

import re
from collections import Counter

#: A loop has to repeat a unit at least this many times in a row to count as
#: sustained. Two or three repetitions of a real sentence are normal emphasis;
#: six in a row is not.
_MIN_CONTIGUOUS_REPEATS = 6

#: The repeated unit must be short enough to be a loop rather than a long,
#: legitimately repeated block (a paragraph of a template, say).
_MAX_UNIT_CHARS = 200

#: A reply shorter than this cannot be a *sustained* loop. Below it the model
#: has not produced enough text for repetition to mean it is stuck.
_MIN_LOOP_WORDS = 60

#: The repeated units must account for this share of the reply's words. A loop
#: runs away with the output; a report that repeats one verdict under distinct
#: headings spends most of its length on the headings.
_MIN_LOOP_SHARE = 0.9

#: Share of a reply's units that must repeat before the reply counts as a model
#: cycling through a small set of phrases rather than writing prose.
_MIN_CYCLE_SHARE = 0.5

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n\s*\n|\n")

#: A unit at or below this many words is a *marker* ("ok.", "PASS.", "done.")
#: rather than a sentence a model would loop on.
_MARKER_MAX_WORDS = 2

#: When markers above account for this share of a *short* reply, the repetition
#: is a compact report (a checklist or status table), not a runaway. On the
#: corpus in tests/test_open_model_replies.py legitimate marker reports sit at
#: 0.00-0.86 and loops cycling through short phrases sit at 1.00.
_MAX_MARKER_SHARE = 0.7

#: A marker report is only a report while it is short. A long reply made
#: entirely of one-word sentences is a runaway, not a summary, so the marker
#: exemption stops applying here — above it the normal contiguous/cyclic rules
#: decide on their own.
_MAX_MARKER_REPORT_WORDS = 120


def _is_compact_marker_report(content: str) -> bool:
    """True for a short reply whose repetition is repeated short markers."""
    return (
        len(content.split()) <= _MAX_MARKER_REPORT_WORDS
        and _repeated_marker_share(content) >= _MAX_MARKER_SHARE
    )


def _repeated_marker_share(content: str) -> float:
    """Share of the reply's units taken up by repeated very short markers."""
    units = [u.strip().casefold() for u in _SENTENCE_SPLIT.split(content) if u.strip()]
    if not units:
        return 0.0
    counts = Counter(u for u in units if len(u.split()) <= _MARKER_MAX_WORDS)
    repeated = sum(c for c in counts.values() if c >= _MIN_CONTIGUOUS_REPEATS)
    return repeated / len(units)


def _longest_contiguous_run(units: list[str]) -> int:
    """Length of the longest run of neighbouring identical units."""
    longest = 0
    run = 1
    for previous, current in zip(units, units[1:]):
        run = run + 1 if current == previous else 1
        longest = max(longest, run)
    return max(longest, run if units else 0)


def _repeated_unit_share(units: list[str]) -> float:
    """Share of the units that a model would only emit if it were looping.

    A unit counts as repeated once it appears ``_MIN_CONTIGUOUS_REPEATS`` times.
    A report's headings appear once or twice and do not count; a cycling model
    repeats every phrase it uses.
    """
    if not units:
        return 0.0
    counts = Counter(units)
    return sum(c for c in counts.values() if c >= _MIN_CONTIGUOUS_REPEATS) / len(units)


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

    Two conditions must both hold, and the first is what keeps structured
    reports out of the verdict:

    1. **A contiguous stretch of the prose is the same unit repeated.** A loop
       is a model stuck emitting the same text over and over, so its repeats
       sit next to each other. A report that prints the same verdict under 30
       distinct headings repeats that verdict 30 times but never twice in a
       row, so it is not a loop however much of the reply the verdict makes up.
    2. **That stretch covers nearly all of the reply's words.** Prose either
       side of the repeated stretch means the model recovered and produced
       something; only a reply that is repetition all the way through is
       withheld. The bar is deliberately high (``_MIN_LOOP_SHARE``).

    Cycles are still caught without one unit repeating in a row: a model
    alternating two sentences ("Attempting.", "Running now.", "Attempting."…)
    has a longest in-a-row run of one, but those units still account for the
    whole reply, so the cycle signal fires and condition 2 confirms it.

    Fenced code is excluded entirely: a repeated log block inside a fence is
    data the user asked for, not a prose loop.
    """
    if "```" in content or "~~~" in content:
        return False

    # A reply shorter than this cannot be a *sustained* loop: below it the model
    # has not produced enough text for repetition to mean it is stuck. Length is
    # measured in words, never in lines — a model looping on one unbroken
    # sentence emits a single "line" of thousands of words.
    total_words = len(content.split())
    if total_words < _MIN_LOOP_WORDS:
        return False

    if _is_compact_marker_report(content):
        # A short checklist or status table that repeats a marker ("ok." x12)
        # restates a compact fact; it is a report, not a model looping. The
        # exemption is length-bounded on purpose: past that length the same
        # markers are a runaway, not a summary.
        return False

    units = [
        unit.strip().casefold()
        for unit in _SENTENCE_SPLIT.split(content)
        if unit.strip()
    ]
    # Only short, sentence-like units can indicate a prose loop.
    candidates = [unit for unit in units if len(unit) <= _MAX_UNIT_CHARS and unit[0].isalpha()]
    if not candidates:
        return False

    # Condition 1: does the repetition sit next to itself? Either one unit
    # repeats in a contiguous stretch ("Retrying now." x1000), or the prose
    # cycles through a small set of units so that nearly every unit repeats
    # even though neighbours differ ("Attempting." "Running." "Attempting."…).
    # A report prints each verdict once between distinct headings, so neither
    # shape holds for it.
    has_contiguous_run = _longest_contiguous_run(candidates) >= _MIN_CONTIGUOUS_REPEATS
    has_cycle = _repeated_unit_share(candidates) >= _MIN_CYCLE_SHARE
    if not (has_contiguous_run or has_cycle):
        return False

    # Condition 2: does the repetition take up nearly all of the reply? Prose
    # outside it means the model recovered and produced something, so the reply
    # is published. The bar is deliberately high (``_MIN_LOOP_SHARE``).
    counts = Counter(candidates)
    repeated_words = sum(
        count * len(unit.split())
        for unit, count in counts.items()
        if count >= _MIN_CONTIGUOUS_REPEATS
    )
    return repeated_words / total_words >= _MIN_LOOP_SHARE
