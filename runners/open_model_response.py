"""Shared reply checks for OpenAI-compatible runner completions.

Every check here runs *before* a runner publishes text or dispatches a tool
call, so a completion that cannot be trusted never reaches the user and never
mutates the session: the runner yields one terminal error and leaves the
partial reply out of both the platform and the saved assistant history.
"""

import re
from collections import Counter
from dataclasses import dataclass, field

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

LEAK_MARKUP_ERROR = "The model's reply leaked tool-protocol markup and was not posted."
REPEATING_REPLY_ERROR = "The model returned a reply that kept repeating itself."


@dataclass(frozen=True)
class ReplyRejection:
    kind: str
    error: str
    evidence: dict = field(default_factory=dict)


def malformed_reply_kind(content: object) -> str | None:
    """Recognize the two observed transport-output failures outside code quotes."""
    rejection = _malformed_reply(content)
    return rejection.kind if rejection else None


def _malformed_reply(content: object) -> ReplyRejection | None:
    if not isinstance(content, str):
        return None
    match = _tool_protocol_match(content)
    if match:
        prefix = content[:match.start()]
        return ReplyRejection("dsml_leak", LEAK_MARKUP_ERROR, {
            "region": [match.start(), match.end()], "coordinate": "character",
            "classification": "unquoted_protocol", "count": 1, "threshold": 1,
            "quoted": False,
            "backslash_escaped": bool((len(prefix) - len(prefix.rstrip("\\"))) % 2),
        })
    flood = _bare_angle_flood(content)
    if flood:
        return ReplyRejection("bare_angle_flood", REPEATING_REPLY_ERROR, flood)
    return None


def completion_error(
    finish_reason: str | None, content: object, *, has_tool_calls: bool,
) -> str | None:
    """Return an error before publishing text or dispatching incomplete tool calls."""
    rejection = completion_rejection(finish_reason, content, has_tool_calls=has_tool_calls)
    return rejection.error if rejection else None


def completion_rejection(
    finish_reason: str | None, content: object, *, has_tool_calls: bool,
) -> ReplyRejection | None:
    if finish_reason == "length":
        return ReplyRejection("output_limit", "The model reached its output limit before completing the reply.")

    if malformed := _malformed_reply(content):
        return malformed
    if not has_tool_calls:
        if not isinstance(content, str) or not content.strip():
            return ReplyRejection("empty_reply", "The model stopped without producing a final reply.")
        if repetition := _repetitive_reply(content):
            return ReplyRejection("prose_repetition", REPEATING_REPLY_ERROR, repetition)
    return None


def _leaks_tool_protocol(content: object) -> bool:
    return _tool_protocol_match(content) is not None


def _tool_protocol_match(content: object) -> re.Match | None:
    """True when a completion's own prose carries tool-protocol markup.

    A reply that *quotes* the markup — in a fenced block or a backtick span,
    which is how a user asks for it to be explained — is content and must be
    published. What must not be published is a reply whose prose ends in leaked
    protocol delimiters, the shape a model produces when it writes a tool call
    out as text.

    The distinction is positional: a marker *inside* a quotation region is
    quoted, a marker *outside* every region is leaked. Regions are computed once
    and consulted per match, so a reply that quotes the markup and then leaks it
    outside the fence is still caught.
    """
    if not isinstance(content, str) or not content:
        return None
    regions = None
    for pattern in _LEAK_PATTERNS:
        for match in pattern.finditer(content):
            if regions is None:
                regions = _quoted_regions(content)
            if not _inside(match.start(), regions):
                prefix = content[content.rfind("\n", 0, match.start()) + 1:match.start()]
                if not (prefix.startswith(("    ", "\t")) or prefix.lstrip().startswith(">")):
                    return match
    return None


#: The provider's reserved full-width vertical bar, U+FF5C.
_BAR = "\uff5c\uff5c"

#: The provider's private-use separator, U+2581 ("lower one eighth block"),
#: which stands between the parts of a protocol keyword: ``tool\u2581calls``.
_SEP = "\u2581"

#: The opening marker: ``<|D|dsml|D|`` where |D| is the reserved bar. The
#: reserved bars around the word are what keep this from matching prose.
_opening_tag = re.compile("<" + _BAR + "dsml" + _BAR, re.IGNORECASE)

#: The closing half of a tool call, which is the half that actually leaked.
#:
#: In the incident the provider appended the closing tags of the *next* call to
#: a finished reply without ever emitting the call, so the reply ended in the
#: bare tail and a whole-token pattern found nothing.
#:
#: Read the token from the inside out. Each keyword is introduced by the
#: separator and then closed by the reserved bars, so a closing fragment *starts*
#: at the separator and carries no leading bars. Requiring bars first is what
#: made the first version of this check miss every fragment it was written for.
#:
#: The separator-then-bars anchor is also what keeps ordinary prose out: the
#: Chinese word for programming ("\u7a0b\u5e8f\u8bbe\u8ba1") and a Markdown
#: table of "tool"/"calls" columns both lack it.
_closing_tag = re.compile(_SEP + _BAR + r"(?:tool|invoke|parameter)", re.IGNORECASE)

#: The closing *tag* form: ``<|D|/|D|invoke|D|>``, with |D| the reserved bar.
#:
#: A second shape reached Slack, and it is not a variant of the one above: it
#: opens with ``<``, closes with ``>`` and carries no private-use separator and
#: no ``dsml`` marker. A reply ending in ``Let me implement it.</|D|invoke|D|>``
#: is a tool call the provider meant to emit structurally and wrote out as text.
#:
#: The ``/`` after ``<`` and the reserved bar are both required, which is what
#: keeps ordinary HTML out: ``<div>``, ``</span>`` and a bare ``</invoke>`` are
#: text, not protocol markup.
_closing_invoke_tag = re.compile(
    "<" + _BAR[0] + "/" + _BAR[0] + r"(?:invoke|parameter|tool_calls)" + _BAR[0] + ">",
    re.IGNORECASE,
)

#: The ``DSML``-named closing tags: ``</|D|DSML|D| invoke>`` and
#: ``</|D|DSML|D| parameter>``, with |D| the reserved bar.
#:
#: The third shape observed, and the one the earlier patterns could not see.
#: Here ``DSML`` is the tag name rather than a marker prefix, so a reply ends in
#: ``Let me implement it.</|D|DSML|D| parameter>`` with no private-use separator
#: and no ``tool▁calls`` keyword anywhere.
#:
#: Deliberately narrow: it requires ``</``, both reserved bars, the exact word
#: ``DSML`` and the closing ``>``, then one of the two keywords this shape uses.
#: A sentence that merely mentions DSML, and an HTML-ish ``</DSML invoke>``
#: without the reserved bars, are ordinary text and stay publishable.
_dsml_closing_tag = re.compile(
    "</" + _BAR[0] + "DSML" + _BAR[0]
    + r"(?:\s+(?:parameter|invoke)\b[^>\n]*)?>",
    re.IGNORECASE,
)

#: Every pattern that marks leaked protocol markup in a reply's own prose.
_LEAK_PATTERNS = (_opening_tag, _closing_tag, _closing_invoke_tag, _dsml_closing_tag)

#: Match line-oriented fences before looking for inline spans in the gaps.
_FENCE_LINE = re.compile(r"(?m)^ {0,3}(`{3,}|~{3,})([^\r\n]*)")
_INLINE_TICKS = re.compile(r"`+")


def _quoted_regions(text: str) -> list[tuple[int, int]]:
    """Matched Markdown fences and same-length inline backtick spans."""
    regions = _fenced_regions(text)
    gaps = list(zip([0, *(end for _, end in regions)],
                    [*(start for start, _ in regions), len(text)]))
    inline = []
    for start, end in gaps:
        ticks = list(_INLINE_TICKS.finditer(text, start, end))
        closing_by_length = {}
        links = {}
        for index in range(len(ticks) - 1, -1, -1):
            size = len(ticks[index].group())
            links[index] = closing_by_length.get(size)
            closing_by_length[size] = index
        index = 0
        while index < len(ticks):
            closing = links[index]
            if closing is None:
                index += 1
            else:
                inline.append((ticks[index].start(), ticks[closing].end()))
                index = closing + 1
    return sorted([*regions, *inline])


def _fenced_regions(text: str) -> list[tuple[int, int]]:
    """Keep matched fences, including longer fences that contain shorter ones."""
    regions = []
    opening = None
    for match in _FENCE_LINE.finditer(text):
        delimiter, suffix = match.groups()
        if opening is None:
            if delimiter[0] != "`" or "`" not in suffix:
                opening = match
        else:
            expected = opening.group(1)
            if delimiter[0] == expected[0] and len(delimiter) >= len(expected) and not suffix.strip():
                regions.append((opening.start(), match.end()))
                opening = None
    return regions


def _inside(position: int, regions: list[tuple[int, int]]) -> bool:
    """True when ``position`` falls inside one of the half-open regions."""
    return any(start <= position < end for start, end in regions)


def _without_fenced_blocks(text: str) -> str:
    """``text`` with every fenced code block replaced by a blank line.

    Used to judge the prose a reply publishes *around* its code blocks. A fenced
    block is data the user asked for and must not count toward a flood measure;
    the prose outside it is still the reply, and still has to be checked.

    Inline code is deliberately **kept**. A sentence like "we pinned
    ``agent_id`` because ``agent_id`` drives it" is prose that mentions an
    identifier, not a code block set apart from the sentence; blanking its spans
    was what turned such a line into the fragment ``"because"``, so repetition
    was compared between stubs rather than between sentences.

    Each removed block collapses to a single newline rather than disappearing, so
    text on either side of a fence cannot fuse into one run: a line before a
    fence and a line after it stay separate units, exactly as the fence had
    always separated them.
    """
    regions = _fenced_regions(text)
    if not regions:
        return _collapse_inline_newlines(text)
    pieces: list[str] = []
    cursor = 0
    for start, end in sorted(regions):
        if start > cursor:
            pieces.append(text[cursor:start])
        pieces.append("\n")
        cursor = end
    if cursor < len(text):
        pieces.append(text[cursor:])
    return _collapse_inline_newlines("".join(pieces))


def _collapse_inline_newlines(text: str) -> str:
    """Replace newlines that fall *inside* an inline code span with spaces.

    An inline span is part of its sentence, so a newline inside one must not
    split that sentence into two units. A span that wraps across a line is still
    one thought, not a line ending. Fenced blocks have already been removed by
    the time this runs, so only spans in what remains are rewritten.
    """
    spans = _quoted_regions(text)
    if not spans:
        return text
    fence_spans = set(_fenced_regions(text))
    chars = list(text)
    for start, end in spans:
        if (start, end) in fence_spans:
            continue
        for index in range(start, end):
            if chars[index] in "\r\n":
                chars[index] = " "
    return "".join(chars)


def _units(content: str) -> list[str]:
    """Split a reply into comparable prose units.

    Sentences and lines both end a unit. Leading Markdown/list punctuation is
    stripped before the ``isalpha`` test so that a heading counts as its own
    unit: ``## Auth`` is what separates one verdict from the next, and it must
    not be discarded.

    Punctuation-only lines belong to the flood check, separate from prose.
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
    return _longest_run(units)[0]


def _longest_run(units: list[str]) -> tuple[int, int]:
    longest, start = 0, 0
    previous, run = None, 0
    for index, current in enumerate(units):
        run = run + 1 if current == previous else 1
        if run > longest:
            longest, start = run, index + 1 - run
        previous = current
    return longest, start


def _worst_window_repetition(units: list[str]) -> tuple[float, int]:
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
        return 0.0, 0

    worst = 0.0
    worst_start = 0
    for start in range(len(units) - _LOOP_WINDOW + 1):
        window = units[start:start + _LOOP_WINDOW]
        score = _repeated_share(window)
        if score > worst:
            worst, worst_start = score, start
        if worst == 1.0:
            break
    return worst, worst_start


def _repeated_share(units: list[str]) -> float:
    """Share of these units that are phrases used at least ``_MIN_WINDOW_OCCURRENCES`` times."""
    if not units:
        return 0.0
    counts = Counter(units)
    repeated = sum(c for c in counts.values() if c >= _MIN_WINDOW_OCCURRENCES)
    return repeated / len(units)


def _repetitive_reply(content: str) -> dict | None:
    """Detect a sustained loop of short prose in a final reply.

    Repetition is judged inside a contiguous window of prose, not across the
    whole reply. That is what separates a loop from a report:

    * A report prints the same verdict under 30 distinct headings. Every other
      unit is a unique heading, so no window is more than half repeated, and the
      headings act as the break.
    * A loop keeps drawing from a small pool of phrases, so every window is
      almost entirely repetition — regardless of how much varied prose precedes
      it, and regardless of the order the phrases come out in.

    Fenced blocks are excluded from the measurement, not from the reply: a
    repeated log block inside a fence is data the user asked for, so it does not
    count, but the prose around it is still judged. Returning early whenever a
    fence appeared anywhere let one short valid example excuse a flood below it.

    Inline code stays in the prose. It is part of the sentence, not a block set
    aside from it, and blanking it reduced sentences to fragments.
    """
    # A reply shorter than this cannot be a *sustained* loop: below it the model
    # has not produced enough text for repetition to mean it is stuck. Length is
    # measured in words, never in lines — a model looping on one unbroken
    # sentence emits a single "line" of thousands of words.
    if len(content.split()) < _MIN_LOOP_WORDS:
        return None

    prose = _without_fenced_blocks(content)
    if len(prose.split()) < _MIN_LOOP_WORDS:
        return None

    if _is_compact_marker_report(prose):
        # A short checklist or status table that repeats a marker ("ok." x12)
        # restates a compact fact; it is a report, not a model looping.
        return None

    units = _units(prose)
    if len(units) < _MIN_CONTIGUOUS_REPEATS:
        return None

    # A contiguous window that is almost entirely repeated phrases. This covers
    # one phrase over and over, a few phrases cycling in a fixed order, and the
    # same few phrases reshuffled — the shape that produced the incident.
    score, start = _worst_window_repetition(units)

    # A reply too short to fill a window is judged as one window, so a short
    # flood is not exempt just for being under the window size.
    if len(units) < _LOOP_WINDOW:
        score = _repeated_share(units)
    if score >= _MIN_WINDOW_REPETITION:
        return {"coordinate": "normalized_prose_unit",
                "region": [start, start + min(len(units), _LOOP_WINDOW)],
                "score": score, "threshold": _MIN_WINDOW_REPETITION,
                "classification": "prose"}

    # Otherwise fall back to an in-a-row run, which also decides a repeated
    # block that is long enough to be a flood inside a longer reply.
    run, start = _longest_run(units)
    if run >= _MIN_CONTIGUOUS_REPEATS and run / len(units) >= _MIN_LOOP_UNIT_SHARE:
        return {"coordinate": "normalized_prose_unit", "region": [start, start + run],
                "count": run, "min_run": _MIN_CONTIGUOUS_REPEATS,
                "score": run / len(units), "threshold": _MIN_LOOP_UNIT_SHARE,
                "classification": "prose"}
    return None


_MIN_BARE_ANGLE_LINES = 100
_MIN_BARE_ANGLE_RUN = 20
_BARE_ANGLE_LINE = re.compile(r"(?m)^ {0,3}<[ \t]*\r?$")


def _bare_angle_flood(content: str) -> dict | None:
    """Count sustained runs of bare '<' lines outside Markdown code quotes."""
    if content.count("<") < _MIN_BARE_ANGLE_LINES:
        return None
    regions = iter(_quoted_regions(content))
    start, end = next(regions, (len(content), len(content)))
    run = 0
    completed = 0
    previous_end = 0
    first_counted = None
    run_start = 0
    for match in _BARE_ANGLE_LINE.finditer(content):
        while match.start() >= end:
            start, end = next(regions, (len(content), len(content)))
        quoted = match.start() < end and match.end() > start
        if quoted or content[previous_end:match.start()].strip():
            if run >= _MIN_BARE_ANGLE_RUN:
                completed += run
                if first_counted is None:
                    first_counted = run_start
            run = 0
        if not quoted:
            if not run:
                run_start = match.start()
            run += 1
            if run >= _MIN_BARE_ANGLE_RUN and completed + run >= _MIN_BARE_ANGLE_LINES:
                return {"coordinate": "character",
                        "region": [run_start if first_counted is None else first_counted, match.end()],
                        "classification": "unquoted_punctuation", "count": completed + run,
                        "min_run": _MIN_BARE_ANGLE_RUN, "threshold": _MIN_BARE_ANGLE_LINES,
                        "quoted": False}
        previous_end = match.end()
    return None
