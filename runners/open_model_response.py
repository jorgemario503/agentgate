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

#: A loop also has to run for this share of the *reply's units*. A reply that
#: repeats one phrase six times and then writes three paragraphs of real
#: analysis is not stuck, it is quoting; a reply whose back half is one phrase
#: over and over is.
_MIN_LOOP_UNIT_SHARE = 0.25

#: The repeated unit must be short enough to be a loop rather than a long,
#: legitimately repeated block (a paragraph of a template, say).
_MAX_UNIT_CHARS = 200

#: A reply shorter than this cannot be a *sustained* loop. Below it the model
#: has not produced enough text for repetition to mean it is stuck.
_MIN_LOOP_WORDS = 60

#: Share of a reply's units that must be part of a repeating cycle before the
#: reply counts as a model cycling through a small set of phrases rather than
#: writing prose.
_MIN_CYCLE_SHARE = 0.5

#: Longest cycle period considered. Model loops cycle through a few
#: sentences; anything longer is a verbatim paragraph repeat, which the
#: in-a-row rule already catches.
_MAX_CYCLE_PERIOD = 12

#: A cycle has to span at least this share of the reply's units to be
#: sustained, mirroring ``_MIN_LOOP_UNIT_SHARE`` for the in-a-row case.
_MIN_CYCLE_UNIT_SHARE = 0.25

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n\s*\n|\n")

#: Leading Markdown and list punctuation. A heading such as ``## Auth`` is a
#: unit in its own right and must survive to break a run of verdicts; dropping
#: it because it starts with ``#`` used to glue the verdicts into a phantom
#: contiguous stretch.
_LEADING_PUNCTUATION = re.compile(r"^[\s#>*\-\u2022\u00b7\d.)\]]+")

#: A unit at or below this many words is a *marker* ("ok.", "PASS.", "done.")
#: rather than a sentence a model would loop on.
_MARKER_MAX_WORDS = 2

#: When markers above account for this share of a *short* reply, the repetition
#: is a compact report (a checklist or status table), not a runaway.
_MAX_MARKER_SHARE = 0.7

#: A marker report is only a report while it is short. A long reply made
#: entirely of one-word sentences is a runaway, not a summary, so the marker
#: exemption stops applying here — above it the normal rules decide.
_MAX_MARKER_REPORT_WORDS = 120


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


def _units(content: str) -> list[str]:
    """Split a reply into comparable prose units.

    Sentences and lines both end a unit. Leading Markdown/list punctuation is
    stripped before the ``isalpha`` test so that a heading counts as its own
    unit: ``## Auth`` is what separates one verdict from the next, and it must
    not be discarded.
    """
    units: list[str] = []
    for raw in _SENTENCE_SPLIT.split(content):
        text = _LEADING_PUNCTUATION.sub("", raw.strip())
        if text and text[0].isalpha() and len(text) <= _MAX_UNIT_CHARS:
            units.append(text.casefold())
    return units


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


def _longest_cycle(units: list[str]) -> int:
    """How many units belong to the longest repeating cycle anywhere in the reply.

    A model that has started looping often cycles through a handful of
    sentences rather than repeating one ("Let me read." "That's the block."
    "That's the edit." … "Let me read."). No unit then repeats in a row, but a
    short pattern does, so the pattern length ``k`` that explains the longest
    stretch is found by testing each plausible ``k`` and counting units that
    belong to at least two matching repetitions.

    ``k`` runs up to ``_MAX_CYCLE_PERIOD``: a cycle longer than that is a
    paragraph repeated verbatim, which the in-a-row rule already catches.
    """
    if not units:
        return 0
    longest = 0
    for k in range(1, min(_MAX_CYCLE_PERIOD, len(units) // 2) + 1):
        run = 0
        for index in range(len(units) - k):
            if units[index] == units[index + k]:
                run += 1
                # A run of `run` matches spans run + k units.
                longest = max(longest, run + k)
            else:
                run = 0
    return longest


def _has_repetitive_reply_tail(content: str) -> bool:
    """Detect a sustained loop of short prose in a final reply.

    Repetition is measured *within a contiguous stretch of prose*, not across
    the whole reply. That is what separates a loop from a report:

    * A report prints the same verdict under 30 distinct headings. The headings
      break the stretch, so the longest in-a-row run is one verdict.
    * A loop keeps emitting the same text with nothing in between, so its run
      is long regardless of how much varied prose precedes it. A model that
      writes two useful paragraphs and then starts repeating itself has still
      not produced a usable reply.

    The stretch must also run for a meaningful share of the reply
    (``_MIN_LOOP_UNIT_SHARE``), so quoting a line six times inside an otherwise
    normal answer is not treated as a flood.

    Fenced code is excluded entirely: a repeated log block inside a fence is
    data the user asked for, not a prose loop.
    """
    if "```" in content or "~~~" in content:
        return False

    # A reply shorter than this cannot be a *sustained* loop: below it the model
    # has not produced enough text for repetition to mean it is stuck. Length is
    # measured in words, never in lines — a model looping on one unbroken
    # sentence emits a single "line" of thousands of words.
    if len(content.split()) < _MIN_LOOP_WORDS:
        return False

    if _is_compact_marker_report(content):
        # A short checklist or status table that repeats a marker ("ok." x12)
        # restates a compact fact; it is a report, not a model looping.
        return False

    units = _units(content)
    if len(units) < _MIN_CONTIGUOUS_REPEATS:
        return False

    # One unit repeated in a contiguous stretch, long enough to be a flood.
    run = _longest_contiguous_run(units)
    if run >= _MIN_CONTIGUOUS_REPEATS and run / len(units) >= _MIN_LOOP_UNIT_SHARE:
        return True

    # A small set of units cycling, with no unit repeating in a row.
    cycle = _longest_cycle(units)
    return (
        cycle >= _MIN_CONTIGUOUS_REPEATS
        and cycle / len(units) >= _MIN_CYCLE_UNIT_SHARE
        and _has_repeated_phrases(units)
    )


def _has_repeated_phrases(units: list[str]) -> bool:
    """True when a loop-like share of the units are phrases used repeatedly.

    Guards the cycle rule against a report whose headings happen to recur: a
    recurring heading is a handful of units, so a repeating pattern cannot
    account for half of them.
    """
    if not units:
        return False
    counts = Counter(units)
    repeating = sum(c for c in counts.values() if c >= _MIN_CONTIGUOUS_REPEATS)
    return repeating / len(units) >= _MIN_CYCLE_SHARE
