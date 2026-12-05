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

#: Size of the sliding prose window, in units, over which repetition is judged.
#: Wide enough that a handful of distinct headings cannot be the whole window,
#: narrow enough that a local flood cannot be diluted by surrounding prose.
_LOOP_WINDOW = 40

#: Share of a window's units that must be repeated phrases before that window
#: is a flood. Measured against real replies: a stuck model cycling a few
#: phrases in any order fills 0.95-1.00 of every window, while a report that
#: repeats one verdict under distinct headings never exceeds 0.50 — every other
#: unit is a unique heading.
_MIN_WINDOW_REPETITION = 0.75

#: A phrase counts as repeated inside a window once it appears this often.
#: Two occurrences are a coincidence; three is a pattern.
_MIN_WINDOW_OCCURRENCES = 3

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


def _worst_window_repetition(units: list[str]) -> float:
    """Highest share of repeated phrases in any contiguous window of units.

    This is the signal that catches a stuck model whose phrases keep changing
    order. Exact-cycle detection needs a fixed period, so a reply that shuffles
    "Let me inspect the module." / "That looks right to me." / "Let me verify
    this part." into a different sequence each time has no repeating cycle and
    slipped through: one real response posted four Slack chunks this way.

    A window does not care about order. If a contiguous stretch is drawn from a
    small pool of phrases, most of that stretch repeats within the window,
    whatever the arrangement.

    Headings break the window naturally: a report whose verdict alternates with
    30 distinct headings is never more than half repeated, because the headings
    are unique.
    """
    if len(units) < _LOOP_WINDOW:
        return 0.0

    worst = 0.0
    for start in range(len(units) - _LOOP_WINDOW + 1):
        window = units[start:start + _LOOP_WINDOW]
        worst = max(worst, _repeated_share(window))
        if worst == 1.0:
            break
    return worst


def _repeated_share(units: list[str]) -> float:
    """Share of these units that are phrases used at least ``_MIN_WINDOW_OCCURRENCES`` times."""
    if not units:
        return 0.0
    counts = Counter(units)
    repeated = sum(c for c in counts.values() if c >= _MIN_WINDOW_OCCURRENCES)
    return repeated / len(units)


def _has_repetitive_reply_tail(content: str) -> bool:
    """Detect a sustained loop of short prose in a final reply.

    Repetition is judged inside a contiguous window of prose, not across the
    whole reply. That is what separates a loop from a report:

    * A report prints the same verdict under 30 distinct headings. Every other
      unit is a unique heading, so no window is more than half repeated, and the
      headings act as the break.
    * A loop keeps drawing from a small pool of phrases, so every window is
      almost entirely repetition — regardless of how much varied prose precedes
      it, and regardless of the order the phrases come out in.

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

    # A contiguous window that is almost entirely repeated phrases. This covers
    # one phrase over and over, a few phrases cycling in a fixed order, and the
    # same few phrases reshuffled — the shape that produced the incident.
    if _worst_window_repetition(units) >= _MIN_WINDOW_REPETITION:
        return True

    # A reply too short to fill a window is judged as one window, so a short
    # flood is not exempt just for being under the window size.
    if len(units) < _LOOP_WINDOW and _repeated_share(units) >= _MIN_WINDOW_REPETITION:
        return True

    # Otherwise fall back to an in-a-row run, which also decides a repeated
    # block that is long enough to be a flood inside a longer reply.
    run = _longest_contiguous_run(units)
    return run >= _MIN_CONTIGUOUS_REPEATS and run / len(units) >= _MIN_LOOP_UNIT_SHARE
