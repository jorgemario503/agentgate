"""Shared reply checks for OpenAI-compatible runner completions.

Every check here runs *before* a runner publishes text or dispatches a tool
call, so a completion that cannot be trusted never reaches the user and never
mutates the session: the runner yields one terminal error and leaves the
partial reply out of both the platform and the saved assistant history.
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

#: Lines that are nothing but shell/markup punctuation, e.g. a lone ``<``.
#:
#: A model that loses the protocol emits these by the hundred between real
#: sentences: the reply reads as a run of bare ``<`` lines interrupted by
#: "let me edit ..." preambles. Each line is a unit the user sees, so it counts
#: toward the flood. ``_units`` used to keep only units that start with a
#: letter, so a 700-line run contributed *nothing* and the reply was measured as
#: a two-unit stub that could not be a loop.
_SYMBOL_LINE = re.compile(r"^[^\w]+$")

#: How long a symbol unit is rendered in the returned list. The exact line is
#: already preserved in the reply; the unit only has to compare equal to its
#: neighbours, and a bounded length keeps a pathological single line cheap.
_SYMBOL_UNIT_MAX_CHARS = 16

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

#: The message returned when a completion leaks tool-protocol markup.
#:
#: Exported so a caller can recognise *this specific* refusal without matching
#: the string: the DeepInfra diagnostic fires only for this outcome, and a
#: literal comparison elsewhere would silently stop matching if the wording
#: ever changed.
LEAK_MARKUP_ERROR = "The model's reply leaked tool-protocol markup and was not posted."


def completion_error(
    finish_reason: str | None, content: object, *, has_tool_calls: bool,
) -> str | None:
    """Return an error before publishing text or dispatching incomplete tool calls."""
    if finish_reason == "length":
        return "The model reached its output limit before completing the reply."

    # Leaked markup is checked whether or not the completion carries tool calls.
    # A model that writes protocol markup into its prose has lost track of the
    # protocol, so its structured calls cannot be trusted either: the turn fails
    # *before* anything is dispatched. Markup quoted in a fence or a span is
    # content, so it does not block dispatch.
    if _leaks_tool_protocol(content):
        return LEAK_MARKUP_ERROR

    if not has_tool_calls:
        # These judge the *prose* of a final reply, so they only apply when the
        # completion is prose. A structured call is dispatched from `tool_calls`,
        # and an empty or repetitive text block beside it is not the reply.
        if not isinstance(content, str) or not content.strip():
            return "The model stopped without producing a final reply."
        if _has_repetitive_reply_tail(content):
            return "The model returned a reply that kept repeating itself."
        # The bare-``<`` flood is a separate shape from a phrase loop, and it is
        # the one that reached the user: hundreds of lines of a single character,
        # with ordinary preambles in between. Judged on the prose outside any
        # fence, so a quoted example does not excuse it.
        if _has_dominant_repetition(content):
            return "The model returned a reply that kept repeating itself."
        return None

    # A flood that a structured call rode along with is still a flood. The call
    # is dispatched on its own terms, but the flooded text block would otherwise
    # be saved into the session beside it and replayed on every later turn, so
    # it is judged here too.
    #
    # The narrower phrase-loop checks deliberately do *not* run here: a preamble
    # beside a real call is not the reply, and an emphasised phrase in it is not
    # a loop. What is not a matter of emphasis is a run of one non-word token
    # hundreds of lines long, and that is what this checks.
    if isinstance(content, str) and _has_dominant_repetition(content):
        return "The model returned a reply that kept repeating itself."
    return None


def _leaks_tool_protocol(content: object) -> bool:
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
        return False
    regions = _quoted_regions(content)
    for pattern in _LEAK_PATTERNS:
        for match in pattern.finditer(content):
            if not _inside(match.start(), regions):
                return True
    return False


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

#: Delimiters that open a quotation region, longest first so a triple fence is
#: matched before the single backtick it contains.
_RUN_FENCES = ("```", "~~~")


def _quoted_regions(text: str) -> list[tuple[int, int]]:
    """Half-open ``[start, end)`` spans of ``text`` that quote markup as content.

    Two kinds of region count: a fenced block delimited by a matched pair of
    triple fences, and an inline span delimited by a matched pair of single
    backticks. An unmatched delimiter is a literal character, not a region
    opener, so an unclosed fence does not swallow the rest of the reply.
    """
    regions: list[tuple[int, int]] = []

    # Fenced blocks first; inline spans are looked for only in the gaps between
    # them, so a fence's own backticks cannot be mistaken for inline spans.
    gaps: list[tuple[int, int]] = []
    cursor = 0
    open_at: int | None = None
    open_fence = ""
    index = 0
    while index < len(text):
        fence = next((f for f in _RUN_FENCES if text.startswith(f, index)), None)
        if fence is None:
            index += 1
            continue
        if open_at is None:
            gaps.append((cursor, index))
            open_at, open_fence = index, fence
        elif fence == open_fence:
            regions.append((open_at, index + len(fence)))
            cursor = index + len(fence)
            open_at = None
        index += len(fence)
    if open_at is None:
        gaps.append((cursor, len(text)))

    for gap_start, gap_end in gaps:
        opened: int | None = None
        for index in range(gap_start, gap_end):
            if text[index] != "`":
                continue
            if opened is None:
                opened = index
            else:
                regions.append((opened, index + 1))
                opened = None

    return regions


def _fenced_regions(text: str) -> list[tuple[int, int]]:
    """Half-open ``[start, end)`` spans of ``text`` inside matched code fences.

    The fenced half of :func:`_quoted_regions`, on its own. Only *fenced* blocks
    are returned: an inline span is code the sentence is built around, not a
    block the sentence is set aside from, so it stays part of the prose that
    repetition is judged on. Stripping inline spans left the comparison reading
    ``"and"``, ``"and"``, ``"."`` in place of the identifiers they had wrapped.

    As in :func:`_quoted_regions`, an unmatched fence delimiter is a literal
    character and opens nothing.
    """
    regions: list[tuple[int, int]] = []
    open_at: int | None = None
    open_fence = ""
    index = 0
    while index < len(text):
        fence = next((f for f in _RUN_FENCES if text.startswith(f, index)), None)
        if fence is None:
            index += 1
            continue
        if open_at is None:
            open_at, open_fence = index, fence
        elif fence == open_fence:
            regions.append((open_at, index + len(fence)))
            open_at = None
        index += len(fence)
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

    A line that starts with punctuation but carries words stays out, as it
    always has: a table row, a rule, a bullet. A line that is *only* punctuation
    is different. A run of bare ``<`` lines is the flood shape, and dropping it
    made a 700-line run invisible to every repetition measure. Those lines are
    kept as a single comparison token so the run itself is what breaks the reply.
    """
    units: list[str] = []
    for raw in _SENTENCE_SPLIT.split(content):
        text = _LEADING_PUNCTUATION.sub("", raw.strip())
        if text and text[0].isalpha() and len(text) <= _MAX_UNIT_CHARS:
            units.append(text.casefold())
            continue
        symbol = raw.strip()
        if symbol and _SYMBOL_LINE.match(symbol):
            units.append(symbol[:_SYMBOL_UNIT_MAX_CHARS])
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
        return False

    prose = _without_fenced_blocks(content)
    if len(prose.split()) < _MIN_LOOP_WORDS:
        return False

    if _is_compact_marker_report(prose):
        # A short checklist or status table that repeats a marker ("ok." x12)
        # restates a compact fact; it is a report, not a model looping.
        return False

    units = _units(prose)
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


#: How long a single run of identical units must be before it is a flood in its
#: own right, independent of how much of the reply it is.
#:
#: ``_MIN_CONTIGUOUS_REPEATS`` (6) is the bar for "repeated emphasis"; it is far
#: too low for a flood, because seven identical lines inside a long report are
#: still a report. This is the bar for the other shape entirely: a stretch of the
#: reply that is one token, over and over, for long enough that no user could be
#: reading it as prose.
_DOMINANT_RUN_UNITS = 20

#: A run of this many *words* of a single non-prose token is a flood with no
#: further argument. Bare ``<`` lines are one word each, so a several-hundred
#: line run lands far above this however the units are counted.
_DOMINANT_RUN_WORDS = 100


def _has_dominant_repetition(content: str) -> bool:
    """Detect a flood by the size of its longest run, not its share of the reply.

    This is the check that holds when the reply is mostly *preamble* sentences:
    "Let me write the module", then 120 bare ``<`` lines, then "Now let me
    edit", and so on. A share-of-the-whole-reply measure cannot see that: the
    preambles are real sentences, so the run is a small fraction of the units
    even when it is hundreds of lines of a single character.

    Two independent bars, either of which is sufficient:

    * a run of ``_DOMINANT_RUN_UNITS`` identical units in a row, or
    * a run whose units are a single token repeated for ``_DOMINANT_RUN_WORDS``
      words — the bare ``<`` shape, where every unit is one word.

    Fenced blocks are excluded from the measurement, not from the reply. A
    repeated log block inside a fence is data the user asked for, so it must not
    count toward a flood; but the prose *outside* the fence is still judged. The
    previous version returned early whenever a fence appeared anywhere, so a
    short valid example at the top of a reply waived the check for everything
    after it — one fenced line excused a thousand bare ``<`` lines below.

    It is applied to a completion that carries tool calls as well, because the
    flooded text is saved beside the call.
    """
    if len(content.split()) < _MIN_LOOP_WORDS:
        return False

    prose = _without_fenced_blocks(content)
    if len(prose.split()) < _MIN_LOOP_WORDS:
        return False

    units = _units(prose)
    if len(units) < _DOMINANT_RUN_UNITS:
        return False

    run_length = _longest_contiguous_run(units)
    if run_length < _DOMINANT_RUN_UNITS:
        return False

    # A long run is only a flood when the thing being repeated is not prose.
    # A model looping on a full sentence already fails the phrase-loop check
    # above; here the target is the other shape entirely — a single non-word
    # token, like a bare ``<``, emitted by the hundred into a reply whose
    # remaining sentences are perfectly ordinary.
    run_token = _longest_run_token(units)
    if not _SYMBOL_LINE.match(run_token):
        return False
    return run_length * len(run_token.split()) >= _DOMINANT_RUN_WORDS


def _longest_run_token(units: list[str]) -> str:
    """The unit value of the longest run of neighbouring identical units."""
    longest_token, longest, current, current_token = "", 0, 1, units[0] if units else ""
    for index in range(1, len(units)):
        if units[index] == units[index - 1]:
            current += 1
        else:
            current, current_token = 1, units[index]
        if current > longest:
            longest, longest_token = current, current_token
    return longest_token or (units[0] if units else "")
