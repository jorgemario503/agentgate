"""Reply validation through each open-model runner and Slack delivery."""

import asyncio
import json
import random
from types import SimpleNamespace

import pytest

from bots import slack
from core.history import JsonFileHistoryStore
from core.sessions import SessionStore
from runners import deepinfra, fireworks, local
from runners.base import PlatformConfig


def _runner_for(backend, monkeypatch, complete):
    if backend == "local":
        async def post(_path, *, json):
            data = await complete(**json)
            return SimpleNamespace(json=lambda: data, raise_for_status=lambda: None)

        monkeypatch.setattr(local.httpx, "AsyncClient", lambda **_: SimpleNamespace(post=post))
        return local.LocalRunner(name="ollama", base_url="https://local.invalid", model="test/main-model")

    async def create(**kwargs):
        data = await complete(**kwargs)
        return SimpleNamespace(model_dump=lambda **_: data, to_dict=lambda: data)

    provider = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    if backend == "deepinfra":
        monkeypatch.setenv("DEEPINFRA_API_KEY", "test")
        monkeypatch.setenv("DEEPINFRA_CONTEXT_WINDOW", "131072")
        monkeypatch.setattr(deepinfra, "AsyncOpenAI", lambda **_: provider)
        return deepinfra.DeepInfraRunner(model="test/main-model")

    monkeypatch.setenv("FIREWORKS_API_KEY", "test")
    monkeypatch.setattr(fireworks, "AsyncOpenAI", lambda **_: provider)
    return fireworks.FireworksRunner(model="test/main-model")


_LOOPING_REPLY = "I’ll inspect the file.\n\n" + "\n".join(
    ("Let me read.", "That’s the block.", "That’s the edit.",
     "Let me do it.", "That’s the change.", "That’s the check.", "That’s it.") * 80
)
_LONG_REPLY = "\n".join(f"Completed and verified check {i}." for i in range(200))
_REPEATED_CODE = "Repeated output from the test fixture:\n```text\n" + "Retry scheduled.\n" * 300 + "```"

#: The provider's reserved full-width vertical bar, and the private-use separator
#: it writes between the parts of a keyword. Built from code points so an editor
#: or shell round-trip cannot quietly substitute a look-alike.
_DSML_BAR = "\uff5c\uff5c"
_DSML_SEP = "\u2581"
_DSML_OPEN = "<" + _DSML_BAR + "dsml" + _DSML_BAR


def _dsml_leaked_tail() -> str:
    """The fragment that reached Slack: the closing tags with no call before them.

    The provider appended the closing tags of the *next* call to a finished reply
    without emitting the call. The fragment starts *inside* the token, so no bars
    precede ``tool``; a pattern anchored on the opening ``dsml`` marker found
    nothing and the fragment was published verbatim.
    """
    return _DSML_SEP + _DSML_BAR + "tool" + _DSML_SEP + "calls" + _DSML_SEP + "begin" + _DSML_BAR


#: A plausible reply whose prose is ordinary and whose tail is leaked markup.
_LEAKED_MARKUP_REPLY = (
    "I updated the retry helper so it only retries transient errors and gives up "
    "after three attempts, and the existing tests still pass.\n\n"
    "Next I'll run the suite and read the failure output.\n"
    + _dsml_leaked_tail()
)

def _dsml_closing_invoke_tag() -> str:
    """The exact tail pasted from the leaked Slack reply, built from code points.

    This is a *different* token shape from the ``tool\u2581calls`` begin form:
    an angle-bracket closing tag, ``<|D|/|D|invoke|D|>`` where |D| is the
    reserved bar. It carries no private-use separator and no ``dsml`` opening
    marker, so the earlier patterns matched nothing and it published verbatim.
    """
    tag = "<" + _DSML_BAR[0] + "/" + _DSML_BAR[0] + "invoke" + _DSML_BAR[0] + ">"
    return "Let me implement it." + tag + "\n" + tag


#: The leaked reply as it actually arrived: ordinary prose, then the pasted tail.
_LEAKED_INVOKE_TAIL_REPLY = (
    "I traced the failure to the retry helper and rewrote the guard so it only "
    "retries transient errors.\n\n" + _dsml_closing_invoke_tag()
)

#: The same pasted tail quoted as content, in a fence and in an inline span.
_QUOTED_INVOKE_TAIL_REPLY = (
    "The leaked tail was a closing invoke tag:\n\n"
    "```text\n" + _dsml_closing_invoke_tag() + "\n```\n\n"
    f"It reaches Slack because nothing dispatches it; inline it looks like "
    f"`{_dsml_closing_invoke_tag().splitlines()[-1]}`."
)

#: The same markup, quoted as content in a fenced block and an inline span. This
#: is what a user gets when they ask for the fragment to be explained.
_QUOTED_MARKUP_REPLY = (
    "The leaked fragment was the closing half of the tool call:\n\n"
    "```text\n" + _dsml_leaked_tail() + "\n```\n\n"
    "It arrived after the prose, so nothing dispatched it. The full marker only "
    f"appears with the opening `{_DSML_OPEN}` marker, and the inline form "
    f"`{_dsml_leaked_tail()}` is quoted here too."
)


# ---------------------------------------------------------------------------
# The exact incident fixture
#
# Written with explicit Unicode escapes so the sequence is unambiguous: the
# tag name is the literal uppercase ``DSML`` wrapped in the provider's reserved
# full-width bar (U+FF5C), and it closes with ``>``. This is a third shape,
# distinct from both the ``\u2581``-separated begin form and the bare
# ``</invoke>`` tag: here ``DSML`` is the tag name itself.
# ---------------------------------------------------------------------------

#: The tail exactly as pasted from the leaked Slack reply. ``\uff5c`` is the
#: reserved bar; note the space before ``parameter`` and ``invoke``.
_EXACT_INCIDENT_TAIL = (
    "Let me implement it.</\uff5cDSML\uff5c parameter>\n</\uff5cDSML\uff5c invoke>"
)

#: The same tail at the end of an otherwise ordinary reply of finished work.
_EXACT_INCIDENT_REPLY = (
    "I traced the failure to the retry helper and rewrote the guard so it only "
    "retries transient errors.\n\n" + _EXACT_INCIDENT_TAIL
)

#: The distinct "let me read/edit" preambles that interrupted each run. In the
#: real reply each round opened with *different* prose, which is what makes the
#: flood the only repetitive thing in the completion: the surrounding sentences
#: are unique, so a window that required the whole reply to be repetitive saw
#: nothing, and the run of ``<`` lines was never a unit at all.
_BARE_LT_PREAMBLES = (
    "Let me write the configuration module now.",
    "I'll run the suite next.",
    "Now let me edit the executor.",
    "Let me read the file again to confirm.",
    "Next I'll check the spawner.",
    "Let me patch paths.py before moving on.",
    "Now I'll append the dataclass.",
    "Let me rewrite the docstring.",
    "I'll reload the settings loader.",
    "Now let me inspect the import block.",
    "Let me extend the test file.",
    "I'll update turn.py next.",
    "Let me verify the executor again.",
    "Now I'll adjust the error message.",
    "Let me extract the helper.",
    "I'll replace the stub.",
)

#: Literal markup fragments that appeared among the flood. They are *text* the
#: model wrote into its reply, not a structured call: none of them opens a
#: reserved-bar token, which is why the leak patterns do not fire on this reply.
_BARE_LT_MARKUP = (
    "<tool_call>",
    "<function=Write>",
    '<parameter name="content">',
)


def _bare_lt_flood(rounds=26, run=120):
    """The incident's reply shape, reproduced.

    Useful prose, then sustained runs of lines that are each a single ``<``,
    interrupted by brief "let me read/edit" preambles that are *different* each
    time, with occasional literal markup fragments written as text.

    Deliberately not a protocol leak and not a phrase loop:

    * a bare ``<`` is not a reserved delimiter, so the markup guard cannot fire;
    * the preambles are unique, so no window of the reply is mostly repeated
      prose — the only repetitive thing is the run itself.

    If either guard can see only one of those shapes, this reply is published.
    """
    lines = [
        "I picked up the new module and checked it against the spec. The import "
        "boundary is clean and the existing tests pass, so the next step is to "
        "write it into the execution package.",
    ]
    for round_index in range(rounds):
        lines.append(_BARE_LT_PREAMBLES[round_index % len(_BARE_LT_PREAMBLES)])
        for position in range(1, run + 1):
            lines.append("<")
            if position % 40 == 0:
                index = (position // 40 + round_index) % len(_BARE_LT_MARKUP)
                lines.append(_BARE_LT_MARKUP[index])
    lines.append("Now the module is written, so let me run the suite.")
    return "\n".join(lines)


#: The flood as it arrived: prose, preambles, bare ``<`` lines, literal markup.
_BARE_LT_FLOOD_REPLY = _bare_lt_flood()

#: The same markup quoted as content, which must stay publishable.
_QUOTED_BARE_LT_MARKUP_REPLY = (
    "The reply I saw was a run of bare `<` lines with literal markup in it:\n\n"
    "```text\n" + _bare_lt_flood(rounds=1, run=8) + "\n```\n\n"
    "In prose the fragments look like `<tool_call>`, `<function=Write>` and "
    '`<parameter name="content">`. None of them is the provider\'s structured '
    "call syntax, which is why the markup guard was silent."
)

#: A flood quoted correctly inside a valid fence. This is data the user asked
#: for — a pasted log or the model's own output being shown — so it is content
#: and the reply is delivered.
_FENCED_BARE_LT_FLOOD_REPLY = (
    "Here is the raw output that filled the channel:\n\n"
    "```text\n" + _bare_lt_flood(rounds=26, run=120) + "\n```\n\n"
    "That is the shape the guard is meant to catch, quoted as evidence rather "
    "than emitted as the reply."
)

#: The bypass shape: a *short, correctly fenced* example, then an unquoted
#: flood in the prose itself. One valid fence at the top must not excuse the
#: text below it.
_SHORT_FENCE_THEN_UNQUOTED_FLOOD = (
    "The marker looks like this:\n\n"
    "```text\n<\n<\n<\n```\n\n"
    "Now here is the reply that followed:\n"
    + "\n".join(["<"] * 900)
)

#: A checklist of distinct commands with distinct purposes. Every line is real
#: content, the lines start with list punctuation, and each mentions inline code.
_DISTINCT_COMMAND_CHECKLIST = "\n".join([
    "- `pytest -q` — run the full suite",
    "- `python scripts/check_criteria_traceability.py` — verify every requirement ID is traced",
    "- `python scripts/check_schema_drift.py` — compare the shipped schema to the spec",
    "- `ruff check .` — lint the tree",
    "- `python -m mypy runners/` — type-check the runner surface",
    "- `git status --short` — confirm a clean worktree",
    "- `git log --oneline -5` — check the commits are the intended ones",
    "- `python -m bots.slack --deepinfra` — start the Slack bot on the runner",
    "- `curl -s localhost:8080/health` — probe the local health endpoint",
    "- `docker compose logs -f api` — follow the api container's log",
])

#: The same checklist where the *framing* prose repeats and only the commands
#: differ. The commands are the content; the repeated tail is boilerplate.
_DISTINCT_COMMANDS_REPEATED_PROSE = "\n".join(
    f"{index}. `make {name}` — then check the output before moving on."
    for index, name in enumerate([
        "build", "test", "lint", "typecheck", "docs",
        "bench", "audit", "package", "clean", "publish",
    ])
)

#: The equivalent text quoted as content: fenced, and inline in a backtick span.
_QUOTED_EXACT_INCIDENT_REPLY = (    "Both leaked closing tags were:\n\n"
    "```text\n" + _EXACT_INCIDENT_TAIL + "\n```\n\n"
    "Nothing dispatched them, so they reached Slack as text. Inline, the second "
    "is `</\uff5cDSML\uff5c invoke>`."
)


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
@pytest.mark.parametrize(
    "finish_reason, reply, tool_calls, error, failed_post",
    [
        ("length", _LONG_REPLY, None, "output limit", None),
        ("length", "I can edit the file.", [
            {"id": "partial", "type": "function",
             "function": {"name": "partial_edit", "arguments": '{"path":'}},
        ], "output limit", None),
        ("stop", _LOOPING_REPLY, None, "repeating itself", None),
        ("stop", "  ", None, "without producing a final reply", None),
        ("stop", _LONG_REPLY, None, None, None),
        ("stop", _REPEATED_CODE, None, None, None),
        ("stop", _LONG_REPLY, None, None, 2),
        ("stop", _LEAKED_MARKUP_REPLY, None, "leaked tool-protocol markup", None),
        ("stop", _QUOTED_MARKUP_REPLY, None, None, None),
    ],
    ids=[
        "output-limit", "truncated-tool-call", "loop", "empty-final-reply",
        "long-reply", "repeated-code", "unconfirmed-delivery",
        "leaked-markup", "quoted-markup",
    ],
)
def test_slack_delivery_for_open_model_completion(
    tmp_path, monkeypatch, backend, finish_reason, reply, tool_calls, error, failed_post,
):
    model_calls = []
    slack_posts = []
    delivery_attempts = []
    reactions = set()
    model_status = []
    delivery_status = []

    async def complete(**kwargs):
        model_calls.append(kwargs)
        model_status.append(set(reactions))
        message = {"role": "assistant", "content": reply, "tool_calls": tool_calls}
        return {"choices": [{"message": message, "finish_reason": finish_reason}]}

    async def post(**kwargs):
        delivery_attempts.append(kwargs["text"])
        delivery_status.append(set(reactions))
        if len(delivery_attempts) == failed_post:
            raise TimeoutError("simulated Slack timeout")
        slack_posts.append(kwargs["text"])

    async def add_reaction(**kwargs):
        reactions.add(kwargs["name"])

    async def remove_reaction(**kwargs):
        reactions.discard(kwargs["name"])

    monkeypatch.setattr(slack, "app", SimpleNamespace(client=SimpleNamespace(
        chat_postMessage=post, reactions_add=add_reaction, reactions_remove=remove_reaction,
    )))

    session_store = SessionStore(str(tmp_path / "sessions"))
    platform = PlatformConfig(session_store=session_store, agent_id="agentgate")
    runner = _runner_for(backend, monkeypatch, complete)
    prompt = "Check the patch."
    asyncio.run(slack._run_and_reply(
        runner, platform, "thread", "channel", prompt, str(tmp_path), None, "message",
    ))

    expected_sends = 2 if backend == "deepinfra" and reply == _LEAKED_MARKUP_REPLY else 1
    assert len(model_calls) == expected_sends
    assert model_status == [{slack.THINKING_EMOJI}] * expected_sends
    assert delivery_status
    assert all(slack.THINKING_EMOJI in status for status in delivery_status)
    if backend == "deepinfra":
        audit = tmp_path / "sessions" / "thread" / "audit.log"
        events = [json.loads(line) for line in audit.read_text().splitlines()]
        delivery, = [event for event in events if event["event"] == "reply_delivery"]
        assert delivery["message_id"] == "message"
        assert delivery["reply_kind"] == ("error" if error else "answer")
        assert delivery["delivery"] == ("unconfirmed" if failed_post else "accepted")
    history = JsonFileHistoryStore.for_runner(session_store.base, runner.name).load("thread")
    assert any(message.get("content") == prompt for message in history)
    if error:
        assert len(slack_posts) == 1
        assert slack_posts[0].startswith("❌ Error:")
        assert error in slack_posts[0]
        if reply.strip():
            assert reply not in slack_posts[0]
        assert all(message.get("role") != "assistant" for message in history)
        assert reactions == {"x"}
    else:
        assert any(message.get("content") == reply for message in history)
        if failed_post:
            assert reactions == {"warning"}
            assert delivery_attempts == [reply[:slack.CHUNK], reply[slack.CHUNK:]]
            assert slack_posts == [reply[:slack.CHUNK]]
        else:
            assert reactions == {"white_check_mark"}
            # The reply is delivered whole; a short one is a single chunk.
            assert slack_posts
            assert "".join(slack_posts) == reply


# ---------------------------------------------------------------------------
# Repetition detection
#
# The loop check has to catch the shapes a stuck model actually emits without
# withholding an ordinary long reply or a report that repeats a short marker.
# Each case below is a shape that the first version of this check got wrong.
# ---------------------------------------------------------------------------

from runners.open_model_response import (  # noqa: E402
    _longest_contiguous_run,
    _units,
    completion_error,
)

def _irregular_phrase_loop(lines=520, seed=11):
    """Synthetic stand-in for the incident reply.

    The model cycled a small pool of phrases but emitted them in a different
    order every time, so there was no fixed period for exact-cycle detection to
    find. The real transcript is not in the repository; this reproduces the
    shape with generated text.
    """
    phrases = [
        "Let me inspect the module.",
        "I'll open the config next.",
        "That looks right to me.",
        "Now I'll check the tests.",
        "That should be fine.",
        "Let me verify this part.",
    ]
    rng = random.Random(seed)
    body = "\n".join(phrases[rng.randrange(len(phrases))] for _ in range(lines))
    return "I reviewed the change and it looks reasonable so far.\n" + body


_LOOPING_SHAPES = {
    "one sentence, no line breaks": "The tests pass. " * 200,
    "one sentence, one per line": "\n".join(["The tests pass."] * 40),
    "two sentences alternating": "\n".join(
        ["Attempting the fix.", "Running now."][i % 2] for i in range(400)
    ),
    "four sentences cycling": "\n".join(
        ["A. That is the file.", "It looks fine.", "Now the next one.", "Moving along."][i % 4]
        for i in range(200)
    ),
    "blank lines between repeats": "\n\n".join(["Retrying the same command now."] * 60),
    "numbering over identical prose": "\n".join(
        f"{i}. Update the runner to validate the completion before publishing."
        for i in range(40)
    ),
    # Regression: a few phrases reshuffled into a different order each time.
    # There is no repeating cycle, so exact-cycle detection found nothing and
    # one response was posted to Slack in four chunks. Kept short of the
    # window size in one variant so the short-reply path is exercised too.
    "irregular phrase loop, 520 lines": _irregular_phrase_loop(520),
    "irregular phrase loop, 60 lines": _irregular_phrase_loop(60, seed=3),
}

_ORDINARY_SHAPES = {
    "distinct filenames": "\n".join(
        f"Updated src/module_{i}.py successfully." for i in range(40)
    ),
    "long distinct report": "\n".join(
        f"Completed and verified check {i}." for i in range(200)
    ),
    "repeated marker checklist": "\n".join(["collected 40 items"] + ["ok."] * 12)
    + "\n40 passed",
    "repeated marker log": "\n".join(["step complete, ok."] * 12),
    "fenced repeated output": "Repeated output:\n```text\n" + "Retry scheduled.\n" * 300 + "```",
    "nested fence": "x\n~~~\nA.\nA.\n~~~\n",
    "emphasis repeated three times": (
        "This is important. This is important. This is important.\nDone."
    ),
}

_VERDICT = "No critical issues were found."
_COMPONENTS = [
    "Auth", "Caching", "Config", "Context", "Errors", "History", "Injection",
    "Logging", "Memory", "Metrics", "Migrations", "Packaging", "Prompts",
    "Runners", "Sessions", "Skills", "Slack", "Storage", "Telemetry", "Tests",
    "Timeouts", "Tokens", "Tools", "Tracing", "Utils", "Validation", "Webhooks",
    "Workers", "Wrappers", "Zones",
]

#: A report that prints one verdict under 30 distinct headings. The verdict is
#: most of the reply's words, but it never repeats twice in a row: the headings
#: between the verdicts are what the user asked for.
_STRUCTURED_REPORT = "\n".join(f"## {name}\n{_VERDICT}" for name in _COMPONENTS)

#: Loops that a global "how much of this reply is repeated words" measure
#: accepts as long as the verdict's share stays under its threshold. They are
#: what a length- or share-only rule lets through.
_LOOP_HIDING_IN_A_REPORT = {
    "one heading, then a long loop": f"## Auth\n{_VERDICT}\n"
    + "\n".join([_VERDICT] * 60),
    "two headings, a loop under each": "## A\n"
    + "\n".join([_VERDICT] * 40)
    + "\n## B\n"
    + "\n".join([_VERDICT] * 40),
}

_STRUCTURED_REPORTS = {
    "30 headings, one verdict each": _STRUCTURED_REPORT,
    "30 headings, verdict plus detail": "\n".join(
        f"## {name}\n{_VERDICT} Verified the module endpoints and its guards."
        for name in _COMPONENTS
    ),
}

#: A complete review verdict, long enough that repeating it under 30 headings
#: makes the verdict the overwhelming majority of the reply's words.
_FULL_VERDICT = (
    "The service is healthy: no critical issues were found, the latency budget "
    "holds, and the error rate is within the agreed envelope."
)

#: Regression: a varied opening followed by a long repetitive tail. Measured
#: across the whole reply the tail is only 84% of the text, so a global
#: "share of repeated words" rule under a 90% bar published this flood. The loop
#: is still a contiguous stretch of 60 identical units at the end.
_VARIED_OPENING_THEN_LOOP = (
    "I looked at the failing build and traced it to the retry helper.\n"
    "The helper retried on every exception, including the ones it should have "
    "re-raised, so a transient network blip turned into an infinite retry loop.\n"
    "I changed it to retry only the transient errors and give up after three "
    "attempts.\n"
    "The change is small and the existing tests still pass.\n\n"
    + "\n".join(["Let me check the next file."] * 60)
)

#: Regression: 30 distinct service headings, each followed by the same complete
#: verdict. The verdict is most of the reply's words, but the headings break the
#: prose, so the report must be delivered whole.
_HEADED_SERVICE_REPORT = "\n".join(
    f"## {name}\n{_FULL_VERDICT}" for name in _COMPONENTS
)

#: The same report, where a single heading is followed by sustained repetition.
_ONE_HEADING_THEN_LOOP = "## Auth\n" + "\n".join([_FULL_VERDICT] * 30)


@pytest.mark.parametrize("shape", _LOOPING_SHAPES)
def test_sustained_loop_is_reported(shape):
    error = completion_error("stop", _LOOPING_SHAPES[shape], has_tool_calls=False)
    assert error and "repeating itself" in error


@pytest.mark.parametrize("shape", _ORDINARY_SHAPES)
def test_ordinary_reply_is_published(shape):
    assert completion_error("stop", _ORDINARY_SHAPES[shape], has_tool_calls=False) is None


@pytest.mark.parametrize("shape", _STRUCTURED_REPORTS)
def test_structured_report_is_published(shape):
    """A verdict repeated under distinct headings is a report, not a loop.

    Regression: the verdict is 71% of the reply's words, so a measure that
    counts repeated words across the whole reply rejected this as a loop.
    """
    assert completion_error("stop", _STRUCTURED_REPORTS[shape], has_tool_calls=False) is None


def test_varied_opening_does_not_hide_a_loop_at_the_end():
    """Regression: 84% repeated text must still be a failed turn.

    The opening is genuine analysis, so a whole-reply share stays just under a
    90% bar and the flood used to reach Slack. Repetition is measured inside the
    contiguous stretch, which is where the model got stuck.
    """
    error = completion_error("stop", _VARIED_OPENING_THEN_LOOP, has_tool_calls=False)
    assert error and "repeating itself" in error


@pytest.mark.parametrize("lines,seed", [(520, 11), (420, 3), (260, 42), (120, 99)])
def test_irregular_phrase_loop_is_reported(lines, seed):
    """Regression: reshuffled phrases have no cycle, but are still a flood.

    Exact-cycle detection needs a fixed period. The incident reply drew from a
    small pool of phrases in a different order each time, so nothing repeated
    in a row and no cycle existed: the reply was published and one response
    became four Slack posts. Repetition inside a contiguous window is
    order-independent, so it catches this.
    """
    reply = _irregular_phrase_loop(lines, seed=seed)
    error = completion_error("stop", reply, has_tool_calls=False)
    assert error and "repeating itself" in error


def test_incident_shaped_reply_is_long_enough_to_have_been_split():
    """The regression above must exercise the shape that actually got split.

    Four Slack posts is what the user saw; a fixture too short to chunk would
    not reproduce the report.
    """
    reply = _irregular_phrase_loop(520)
    assert len(reply) > 3 * slack.CHUNK
    # A handful of distinct phrases, reshuffled: no exact cycle exists.
    assert len(set(reply.splitlines())) <= 8


def test_long_verdict_under_30_headings_is_delivered():
    """Regression: headings break the stretch, so the report is not a loop.

    The verdict is a complete sentence and the bulk of the reply's words; the
    30 distinct headings are what the user asked for and must not be withheld.
    """
    assert completion_error("stop", _HEADED_SERVICE_REPORT, has_tool_calls=False) is None


def test_single_heading_followed_by_sustained_repetition_is_reported():
    """Removing the heading blind spot must not exempt a real flood."""
    error = completion_error("stop", _ONE_HEADING_THEN_LOOP, has_tool_calls=False)
    assert error and "repeating itself" in error


def test_markdown_headings_break_a_run_of_verdicts():
    """A heading is a unit: ``## Auth`` must separate one verdict from the next.

    Regression: headings start with ``#``, failed an ``isalpha`` unit test, and
    were dropped, gluing 30 verdicts into a phantom contiguous run of 30.
    """
    assert _longest_contiguous_run(_units(_HEADED_SERVICE_REPORT)) == 1


@pytest.mark.parametrize("shape", _LOOP_HIDING_IN_A_REPORT)
def test_loop_behind_a_heading_is_still_reported(shape):
    """Publishing structured reports must not create a hole for real loops."""
    error = completion_error("stop", _LOOP_HIDING_IN_A_REPORT[shape], has_tool_calls=False)
    assert error and "repeating itself" in error


def test_repetition_is_not_checked_when_a_structured_call_is_dispatched():
    """A call beside ordinary prose is validated on its own terms.

    Repetition of a *phrase* is a property of a final reply: when the model
    emits a structured call, the prose beside it is a preamble, not the answer,
    and an emphasised phrase in it is not a loop. The flood bar below is a
    different measure; this pins the phrase-loop measure staying out of the way.
    """
    content = _LOOPING_SHAPES["one sentence, no line breaks"]
    assert completion_error("tool_calls", content, has_tool_calls=True) is None


def test_output_limit_wins_over_a_usable_looking_reply():
    assert "output limit" in completion_error("length", "Looks complete.", has_tool_calls=False)


# ---------------------------------------------------------------------------
# Leaked tool-protocol markup
#
# A model that means to call a tool but writes the call out as text produces a
# reply ending in the provider's protocol delimiters. Nothing dispatches it —
# it is not a ``tool_calls`` entry — so the raw markup reached Slack as the tail
# of an ordinary-looking reply. That is now a failed turn.
# ---------------------------------------------------------------------------


def test_leaked_markup_is_reported():
    """The reproduced fragment is a failed turn, not a reply to publish."""
    error = completion_error("stop", _LEAKED_MARKUP_REPLY, has_tool_calls=False)
    assert error and "leaked tool-protocol markup" in error


def test_leaked_markup_is_not_an_empty_reply():
    """The tail is text, so it must be diagnosed as a leak, not as no reply.

    Without the check the reply is non-empty and well formed, so it published as
    a successful answer. That is the incident.
    """
    leak = completion_error("stop", _LEAKED_MARKUP_REPLY, has_tool_calls=False)
    empty = completion_error("stop", "", has_tool_calls=False)
    assert leak and leak != empty


def test_leaked_closing_call_is_reported():
    """The whole closing half of a call is caught, not only the bare tail."""
    reply = ("I ran the suite and it passed.\n"
             + _DSML_SEP + _DSML_BAR + 'invoke name="Bash"' + _DSML_BAR)
    error = completion_error("stop", reply, has_tool_calls=False)
    assert error and "leaked tool-protocol markup" in error


def test_quoted_tool_protocol_markup_is_published():
    """Quoting the markup in a fence or a backtick span is content."""
    assert completion_error("stop", _QUOTED_MARKUP_REPLY, has_tool_calls=False) is None


def test_quoted_markup_does_not_excuse_a_real_leak():
    """Quoting must not open a hole: an unfenced tail still fails the turn."""
    reply = _QUOTED_MARKUP_REPLY + "\n" + _dsml_leaked_tail()
    error = completion_error("stop", reply, has_tool_calls=False)
    assert error and "leaked tool-protocol markup" in error


def test_unclosed_fence_does_not_waive_the_leak_check():
    """An unpaired fence is a literal, not a region that hides everything after it."""
    reply = "Before.\n```\n" + _LEAKED_MARKUP_REPLY
    error = completion_error("stop", reply, has_tool_calls=False)
    assert error and "leaked tool-protocol markup" in error


def test_reserved_bars_do_not_trip_on_ordinary_prose():
    """The check is anchored on the reserved delimiter, so near-misses pass.

    A Markdown table whose columns are "tool" and "calls", and the Chinese word
    for programming, are both look-alike free text.
    """
    prose = (
        "| tool | calls |\n|---|---|\n| bash | 3 |\n\n"
        "\u7a0b\u5e8f\u8bbe\u8ba1\u8bed\u8a00\u662f\u975e\u5e38\u901a\u7528\u7684\u3002\n"
    )
    assert completion_error("stop", prose, has_tool_calls=False) is None


def test_leak_blocks_dispatch_even_when_tool_calls_are_populated():
    """Unquoted leaked markup fails the completion before its calls are dispatched.

    A completion that both leaks markup into the prose *and* carries structured
    tool calls must not run those calls: the leaked text shows the model lost
    track of the protocol, so the calls cannot be trusted either.
    """
    content = "I will implement it.\n" + _dsml_leaked_tail()
    error = completion_error("tool_calls", content, has_tool_calls=True)
    assert error and "leaked tool-protocol markup" in error


def test_pasted_invoke_tail_blocks_dispatch_when_tool_calls_are_populated():
    """The pasted tail likewise fails a completion that carries tool calls."""
    error = completion_error("tool_calls", _LEAKED_INVOKE_TAIL_REPLY, has_tool_calls=True)
    assert error and "leaked tool-protocol markup" in error


def test_validator_allows_clean_prose_with_tool_calls():
    """The common case: a structured call with ordinary prose is unaffected."""
    assert completion_error(
        "tool_calls", "I will read the file next.", has_tool_calls=True,
    ) is None


def test_validator_allows_quoted_markup_with_tool_calls():
    """Quoted markup beside a real call is content, so the call is not blocked."""
    assert completion_error(
        "tool_calls", _QUOTED_MARKUP_REPLY, has_tool_calls=True,
    ) is None
    assert completion_error(
        "tool_calls", _QUOTED_INVOKE_TAIL_REPLY, has_tool_calls=True,
    ) is None


# ---------------------------------------------------------------------------
# The pasted tail from the leaked Slack reply
#
# A second token shape reached Slack: the angle-bracket closing invoke tag
# ``<|D|/|D|invoke|D|>``. It has no ``dsml`` opening marker and no private-use
# separator, so it is a distinct pattern rather than a variant of the one above.
# ---------------------------------------------------------------------------


def test_pasted_invoke_tail_is_reported():
    """The exact leaked tail is a failed turn, not a reply to publish."""
    error = completion_error("stop", _LEAKED_INVOKE_TAIL_REPLY, has_tool_calls=False)
    assert error and "leaked tool-protocol markup" in error


def test_pasted_invoke_tail_is_not_an_empty_reply():
    """It is text, so it must be diagnosed as a leak, not as no reply at all."""
    leak = completion_error("stop", _LEAKED_INVOKE_TAIL_REPLY, has_tool_calls=False)
    empty = completion_error("stop", "", has_tool_calls=False)
    assert leak and leak != empty


def test_quoted_invoke_tail_is_published():
    """Quoting the same tail in a fence or a span is content."""
    assert completion_error("stop", _QUOTED_INVOKE_TAIL_REPLY, has_tool_calls=False) is None


def test_quoted_invoke_tail_does_not_excuse_a_real_leak():
    """Quoting must not open a hole: an unfenced tail still fails the turn."""
    reply = _QUOTED_INVOKE_TAIL_REPLY + "\n\n" + _dsml_closing_invoke_tag()
    error = completion_error("stop", reply, has_tool_calls=False)
    assert error and "leaked tool-protocol markup" in error


def test_ordinary_html_tags_are_not_a_leak():
    """The angle-bracket shape is anchored on the reserved bar, so HTML passes.

    ``<div>``, ``</span>`` and a bare ``</invoke>`` are ordinary text; only the
    provider's ``/``-prefixed, bar-delimited tag is protocol markup.
    """
    prose = (
        "Render it as <div class=\"x\"> and close with </span>.\n"
        "A plain </invoke> tag without the reserved bar is not protocol markup.\n"
    )
    assert completion_error("stop", prose, has_tool_calls=False) is None


# ---------------------------------------------------------------------------
# The exact incident fixture
#
# The signature held out of the earlier rounds: ``</\uff5cDSML\uff5c invoke>``.
# The tag name is the literal ``DSML`` between reserved bars, so a pattern that
# looks for the private-use separator or a bare ``/invoke`` misses it entirely.
# ---------------------------------------------------------------------------


def test_exact_incident_fixture_is_reported():
    """The exact pasted tail fails the turn instead of publishing."""
    error = completion_error("stop", _EXACT_INCIDENT_REPLY, has_tool_calls=False)
    assert error and "leaked tool-protocol markup" in error


def test_exact_incident_fixture_is_not_an_empty_reply():
    """It is text, so it must be diagnosed as a leak, not as no reply at all."""
    leak = completion_error("stop", _EXACT_INCIDENT_REPLY, has_tool_calls=False)
    empty = completion_error("stop", "", has_tool_calls=False)
    assert leak and leak != empty


def test_exact_incident_fixture_blocks_dispatch_when_tool_calls_populated():
    """Unquoted leaked markup fails before the accompanying calls are dispatched."""
    error = completion_error("tool_calls", _EXACT_INCIDENT_REPLY, has_tool_calls=True)
    assert error and "leaked tool-protocol markup" in error


def test_quoted_exact_incident_fixture_is_published():
    """The equivalent text quoted in a fence or a span is content."""
    assert completion_error(
        "stop", _QUOTED_EXACT_INCIDENT_REPLY, has_tool_calls=False,
    ) is None


def test_quoted_exact_incident_fixture_allows_dispatch():
    """Quoted, it is content, so a structured call beside it still runs."""
    assert completion_error(
        "tool_calls", _QUOTED_EXACT_INCIDENT_REPLY, has_tool_calls=True,
    ) is None


def test_quoted_exact_fixture_does_not_excuse_a_real_leak():
    """Quoting must not open a hole: an unfenced tail still fails the turn."""
    reply = _QUOTED_EXACT_INCIDENT_REPLY + "\n\n" + _EXACT_INCIDENT_TAIL
    error = completion_error("stop", reply, has_tool_calls=False)
    assert error and "leaked tool-protocol markup" in error


def test_dsml_named_tags_are_anchored_on_the_reserved_bar():
    """Only the bar-delimited ``DSML`` tag is markup, not the word itself.

    A sentence that merely mentions DSML, and an HTML-ish tag without the
    reserved bar, are ordinary text.
    """
    prose = (
        "The provider uses a DSML dialect for tool calls.\n"
        "A plain </DSML invoke> without the reserved bar is not protocol markup.\n"
    )
    assert completion_error("stop", prose, has_tool_calls=False) is None


def test_output_limit_still_wins_over_leaked_markup():
    """The existing output-limit diagnosis is checked first and kept."""
    error = completion_error("length", _LEAKED_MARKUP_REPLY, has_tool_calls=False)
    assert error and "output limit" in error


# ---------------------------------------------------------------------------
# The bare-``<`` flood
#
# The deepest failure of this guard: a completion whose prose is a sustained run
# of lines that are each a single ``<``, interrupted by usable "let me read"
# preambles and occasional literal markup, and whose tail is *not* a protocol
# token at all.
#
# Two separate holes let it through:
#
# * ``_units`` only keeps a unit whose first character is a letter, so 700 lines
#   of ``<`` are not prose units at all and every repetition measure saw a two
#   unit reply that could not be a loop.
# * The markup patterns are anchored on the provider's reserved bar or the
#   private-use separator, so a bare ``<`` and a literal ``<tool_call>`` inside
#   ordinary prose are not leaks. Nor should they be: they are text the model
#   wrote, not a call. The flood has to be caught as a flood.
# ---------------------------------------------------------------------------


def test_bare_lt_flood_is_reported():
    """Prose, then a sustained run of bare ``<`` lines, is a failed turn."""
    error = completion_error("stop", _BARE_LT_FLOOD_REPLY, has_tool_calls=False)
    assert error and "repeating itself" in error


def test_bare_lt_flood_is_not_a_leak_and_not_a_reply():
    """The flood is caught by the repetition guard, not by the markup guard.

    Pinning the mechanism matters: the fixture exists to prove the guard holds
    when there are no tags to match, so a future change that only special-cases
    markup would silently reopen this hole.
    """
    from runners.open_model_response import _leaks_tool_protocol

    assert not _leaks_tool_protocol(_BARE_LT_FLOOD_REPLY)
    error = completion_error("stop", _BARE_LT_FLOOD_REPLY, has_tool_calls=False)
    assert error and "repeating itself" in error
    assert "leaked tool-protocol markup" not in error


def test_bare_lt_flood_is_long_enough_to_have_been_split():
    """The shape that reached Slack is several chunks, not a one-post reply."""
    assert len(_BARE_LT_FLOOD_REPLY) > 2 * slack.CHUNK
    assert _BARE_LT_FLOOD_REPLY.count("\n<\n") > 1000


def test_bare_lt_flood_has_no_phrase_loop_of_its_own():
    """The fixture isolates the failure: none of its *prose* is repetitive.

    The preambles are all distinct, and the reply's ordinary sentences are
    unique, so a window of the reply's prose is not a flood. The only repetitive
    thing present is the run of bare ``<`` lines.

    This is the property the previous guard lacked. Its unit splitter dropped
    punctuation-only lines, so the run contributed no units at all and the reply
    was left as a short list of unique preambles with a phrase-repetition score
    of zero — which is why it was published. The assertions below reproduce that
    view directly: a reply whose prose carries no phrase loop at all.
    """
    prose_units = _units(_BARE_LT_FLOOD_REPLY)
    prose_only = [unit for unit in prose_units if any(ch.isalpha() for ch in unit)]
    # 29 prose units: the two opening sentences, 26 preambles and the closing
    # one. Only the two long opening sentences are multi-sentence, so the
    # count is a couple above the distinct preamble count; nothing here repeats.
    assert len(prose_only) < 35
    assert len(set(prose_only)) > 0.6 * len(prose_only)
    # Distinct preambles, one per round, as in the session this reproduces.
    preambles = [line for line in _BARE_LT_FLOOD_REPLY.splitlines()
                 if line.startswith(("Let me", "I'll", "Next", "Now"))]
    assert len(preambles) >= len(_BARE_LT_PREAMBLES)
    assert len(set(preambles)) > 1


def test_bare_lt_flood_is_reported_without_a_final_tool_marker():
    """The guard fires on the flood alone, with no tag anywhere in the reply."""
    plain = "\n".join(["<"] * 700)
    for reply in (
        "Intro prose.\n\n" + plain,
        "Intro prose.\n\n" + plain + "\nLet me write it.",
        "Let me inspect the client.\n" + plain + "\n<tool_call>",
        "Reading the client.\n<tool_call>" + "".join("\n<" for _ in range(700)),
    ):
        error = completion_error("stop", reply, has_tool_calls=False)
        assert error and "repeating itself" in error, repr(reply[:40])


def test_bare_lt_flood_blocks_a_completion_that_carries_tool_calls():
    """A flooded completion's structured calls are not dispatched either.

    The model said it would edit and then flooded; a call in the same completion
    is not trustworthy evidence that it finished the thought.
    """
    with_calls = [{"id": "call_1", "type": "function",
                   "function": {"name": "Read", "arguments": '{"file_path": "note.txt"}'}}]
    error = completion_error("stop", _BARE_LT_FLOOD_REPLY, has_tool_calls=bool(with_calls))
    assert error and "repeating itself" in error


def test_bare_lt_flood_does_not_fire_on_a_short_run():
    """A handful of ``<`` lines is formatting, not a flood."""
    for reply in (
        "Three list bullets:\n<\n<\n<\n",
        "\n".join(["<"] * 20),
        "A table:\n" + "\n".join(["<"] * 40) + "\ndone",
    ):
        assert completion_error("stop", reply, has_tool_calls=False) is None, repr(reply[:40])


def test_quoted_bare_lt_markup_is_published():
    """A reply whose flood is quoted in a fence is content, and is delivered.

    The fence excludes the *contents* from the flood measure; it does not waive
    the check for the reply. This is the half of the pair that must keep
    working: a model showing the output it was asked about is not flooding.
    """
    assert completion_error("stop", _FENCED_BARE_LT_FLOOD_REPLY, has_tool_calls=False) is None


def test_distinct_command_checklist_is_published():
    """A checklist of distinct commands is a report, not a flood, and passes.

    Each line is a different command with a different purpose, which is exactly
    the shape a "here is what to run" answer takes. It is short, its lines start
    with list punctuation, and it mentions inline code — three properties the
    flood measures touch, so it is pinned as a passing regression rather than
    left to chance.
    """
    assert completion_error("stop", _DISTINCT_COMMAND_CHECKLIST, has_tool_calls=False) is None


def test_distinct_commands_with_repeated_prose_are_published():
    """Repeated *framing* prose around distinct commands is still a checklist.

    The trailing "then check the output" is the same on every line; the commands
    are not. A measure that only counted the repeated prose would withhold a
    perfectly good answer, so this case sits beside the passing checklist.
    """
    assert completion_error(
        "stop", _DISTINCT_COMMANDS_REPEATED_PROSE, has_tool_calls=False,
    ) is None


def test_short_fenced_example_does_not_excuse_an_unquoted_flood():
    """The other half: one valid fence must not waive the prose beneath it.

    Regression: the check returned early whenever a fence appeared anywhere in
    the reply, so a three-line valid example at the top excused nine hundred
    unquoted ``<`` lines below it. Quoted regions are now excluded from the
    measurement while the surrounding prose is still judged.
    """
    error = completion_error("stop", _SHORT_FENCE_THEN_UNQUOTED_FLOOD, has_tool_calls=False)
    assert error and "repeating itself" in error


def test_unclosed_fence_does_not_waive_the_flood_check():
    """An unpaired fence is a literal, not a region that hides what follows."""
    reply = "Before.\n```\n" + "\n".join(["<"] * 900)
    error = completion_error("stop", reply, has_tool_calls=False)
    assert error and "repeating itself" in error


def test_flood_before_a_valid_fence_is_still_reported():
    """The fence's position in the reply does not matter."""
    reply = "\n".join(["<"] * 900) + "\n\n```text\nok\n```\n"
    error = completion_error("stop", reply, has_tool_calls=False)
    assert error and "repeating itself" in error


def test_fenced_blocks_are_excluded_without_fusing_neighbours():
    """Text either side of a fence stays separate units, and inline code stays."""
    from runners.open_model_response import _without_fenced_blocks

    stripped = _without_fenced_blocks("alpha\n```\ncode\n```\nbeta")
    assert "code" not in stripped
    assert "alpha" in stripped and "beta" in stripped
    assert stripped.count("\n") >= 2


def test_inline_code_is_preserved_in_the_compared_prose():
    """Inline code is part of its sentence, so it survives the comparison.

    Regression: inline spans were stripped along with fenced blocks, which left
    a line like "we pinned `agent_id` because `agent_id` drives it" as the
    fragment "because" — so repetition was compared between stubs rather than
    between what the reply actually says.
    """
    from runners.open_model_response import _without_fenced_blocks, _units

    prose = "Updated `agent_id` and `session_store`, then `session_store` again."
    assert _without_fenced_blocks(prose) == prose
    units = _units(prose)
    assert units == [prose.casefold()]


def test_ordinary_markdown_with_angle_brackets_is_published():
    """Ordinary Markdown that uses angle brackets is untouched."""
    prose = (
        "# Notes\n\n"
        "- The call was `<tool_call>` and `<function=Read>` in the log.\n"
        "- Autoclose tags: <br>, <hr>, </div>.\n"
        "| col | value |\n|---|---|\n| a | 1 |\n\n"
        "```html\n<div class=\"x\">&lt;not markup&gt;</div>\n```\n\n"
        "That is all.\n"
    )
    assert completion_error("stop", prose, has_tool_calls=False) is None


def test_valid_structured_call_with_bare_lt_prose_is_unaffected():
    """A real call beside ordinary prose still dispatches: the failure is the flood."""
    assert completion_error(
        "tool_calls", "Reading the note now.", has_tool_calls=True,
    ) is None


# ---------------------------------------------------------------------------
# Leaked markup with tool calls populated, through the runner and Slack path
#
# The leak check runs whether or not `tool_calls` is populated. If the prose
# carries unquoted protocol markup the completion fails *before* dispatch; clean
# prose, or markup quoted in a fence or a span, still dispatches the call.
# ---------------------------------------------------------------------------


def _leak_harness(tmp_path, monkeypatch, backend, responses):
    """Drive one turn through a real runner and the Slack adapter.

    `responses` is a list of provider payloads, one per inference. Returns the
    Slack posts, the reactions seen, and the saved history for the thread.
    """
    calls, posts, reactions = [], [], set()

    async def complete(**kwargs):
        calls.append(kwargs)
        return responses[min(len(calls) - 1, len(responses) - 1)]

    async def post(**kwargs):
        posts.append(kwargs["text"])

    async def add_reaction(**kwargs):
        reactions.add(kwargs["name"])

    async def remove_reaction(**kwargs):
        reactions.discard(kwargs["name"])

    monkeypatch.setattr(slack, "app", SimpleNamespace(client=SimpleNamespace(
        chat_postMessage=post, reactions_add=add_reaction, reactions_remove=remove_reaction,
    )))

    session_store = SessionStore(str(tmp_path / "sessions"))
    platform = PlatformConfig(session_store=session_store, agent_id="agentgate")
    runner = _runner_for(backend, monkeypatch, complete)
    asyncio.run(slack._run_and_reply(
        runner, platform, "thread", "channel", "Fix it.", str(tmp_path), None, "message",
    ))
    history = JsonFileHistoryStore.for_runner(session_store.base, runner.name).load("thread")
    return calls, posts, reactions, history


def _provider_reply(content, finish_reason="stop", tool_calls=None):
    return {"choices": [{"message": {
        "role": "assistant", "content": content, "tool_calls": tool_calls,
    }, "finish_reason": finish_reason}]}


#: A structured call to a real registry tool, so dispatch is observable.
_READ_CALL = [{
    "id": "call_1", "type": "function",
    "function": {"name": "Read", "arguments": '{"file_path": "note.txt"}'},
}]


def _write_note(tmp_path):
    (tmp_path / "note.txt").write_text("hello from the file\n")


def _leak_free(*texts):
    """True when none of `texts` carries any known protocol-markup signature."""
    bar = _DSML_BAR[0]
    markers = (
        _DSML_SEP,                          # the ▁-separated begin form
        bar + "/" + bar,                    # a bar-delimited closing tag
        "</" + bar + "DSML" + bar,          # the exact incident signature
    )
    return not any(marker in text for text in texts for marker in markers)


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
@pytest.mark.parametrize(
    "reply",
    [_LEAKED_INVOKE_TAIL_REPLY, _LEAKED_MARKUP_REPLY],
    ids=["pasted-invoke-tail", "begin-tail"],
)
def test_leaked_markup_with_tool_calls_fails_before_dispatch(
    tmp_path, monkeypatch, backend, reply,
):
    """A completion that leaks markup *and* carries calls must not run them.

    One failure notice, the error reaction, and the leaked text absent from both
    Slack and the saved assistant history — and no tool executed.
    """
    _write_note(tmp_path)
    calls, posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, backend,
        [_provider_reply(reply, "tool_calls", _READ_CALL)],
    )

    assert len(calls) == 1
    assert len(posts) == 1
    assert posts[0].startswith("❌ Error:")
    assert "leaked tool-protocol markup" in posts[0]
    assert reactions == {"x"}
    # The call never ran: no tool result was recorded.
    assert not any(m.get("role") == "tool" for m in history)
    assert all(m.get("role") != "assistant" for m in history)
    # Neither the prose nor the leaked tail reached Slack or history.
    assert _leak_free(*posts)
    assert _leak_free(*(m["content"] for m in history
                        if m.get("role") == "assistant" and isinstance(m.get("content"), str)))


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
def test_clean_prose_with_tool_calls_still_dispatches(tmp_path, monkeypatch, backend):
    """The ordinary case is untouched: a call beside clean prose runs."""
    _write_note(tmp_path)
    calls, posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, backend,
        [_provider_reply("Reading the note.", "tool_calls", _READ_CALL),
         _provider_reply("Done.")],
    )

    assert len(calls) == 2
    assert any(m.get("role") == "tool" and "hello from the file" in str(m.get("content"))
               for m in history)
    assert "".join(posts) == "Reading the note.\nDone."
    assert reactions == {"white_check_mark"}


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
@pytest.mark.parametrize(
    "reply",
    [_QUOTED_INVOKE_TAIL_REPLY, _QUOTED_MARKUP_REPLY],
    ids=["fenced-invoke-tail", "fenced-begin-tail"],
)
def test_quoted_markup_with_tool_calls_still_dispatches(
    tmp_path, monkeypatch, backend, reply,
):
    """Markup quoted in a fence is content, so the accompanying call still runs."""
    _write_note(tmp_path)
    calls, posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, backend,
        [_provider_reply(reply, "tool_calls", _READ_CALL), _provider_reply("Done.")],
    )

    assert len(calls) == 2
    assert any(m.get("role") == "tool" for m in history)
    assert reactions == {"white_check_mark"}


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
def test_leak_after_completed_tool_work_preserves_earlier_round(tmp_path, monkeypatch, backend):
    """A completed earlier round survives; only the leaked final reply is dropped."""
    _write_note(tmp_path)
    calls, posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, backend,
        [_provider_reply("Reading.", "tool_calls", _READ_CALL),
         _provider_reply(_LEAKED_INVOKE_TAIL_REPLY)],
    )

    assert len(calls) == (3 if backend == "deepinfra" else 2)
    assert len(posts) == 1 and posts[0].startswith("❌ Error:")
    assert reactions == {"x"}
    # The completed tool round is preserved...
    assert any(m.get("role") == "tool" and "hello from the file" in str(m.get("content"))
               for m in history)
    assert any(m.get("role") == "assistant" and m.get("tool_calls") for m in history)
    # ...and the leaked final reply is not.
    assistant_text = [m["content"] for m in history
                      if m.get("role") == "assistant" and isinstance(m.get("content"), str)]
    assert _leak_free(*assistant_text)
    assert _leak_free(*posts)


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
def test_output_limit_diagnosis_is_unchanged(tmp_path, monkeypatch, backend):
    """The output-limit case keeps its own message and the error reaction."""
    calls, posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, backend, [_provider_reply(_LONG_REPLY, "length")],
    )

    assert len(calls) == 1
    assert len(posts) == 1 and posts[0].startswith("❌ Error:")
    assert "output limit" in posts[0]
    assert reactions == {"x"}
    assert all(m.get("role") != "assistant" for m in history)


# ---------------------------------------------------------------------------
# The exact incident fixture through the runner and the Slack path
#
# The held-out signature, on every backend: one failure notice, the error
# reaction, no partial reply in Slack or history, and nothing dispatched.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
def test_exact_incident_fixture_posts_one_failure_notice(tmp_path, monkeypatch, backend):
    """The exact leaked tail reaches the user as one failure notice and nothing else."""
    calls, posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, backend, [_provider_reply(_EXACT_INCIDENT_REPLY)],
    )

    assert len(calls) == (2 if backend == "deepinfra" else 1)
    assert len(posts) == 1
    assert posts[0].startswith("❌ Error:")
    assert "leaked tool-protocol markup" in posts[0]
    assert reactions == {"x"}
    # No partial reply in Slack: neither the finished prose nor the tail.
    assert "retry helper" not in posts[0]
    assert _leak_free(*posts)
    assert "DSML" not in posts[0]
    # No partial reply in assistant history either.
    assert all(m.get("role") != "assistant" for m in history)


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
def test_exact_incident_fixture_blocks_dispatch(tmp_path, monkeypatch, backend):
    """The same completion carrying tool calls dispatches none of them."""
    _write_note(tmp_path)
    calls, posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, backend,
        [_provider_reply(_EXACT_INCIDENT_REPLY, "tool_calls", _READ_CALL)],
    )

    assert len(calls) == 1
    assert len(posts) == 1 and posts[0].startswith("❌ Error:")
    assert reactions == {"x"}
    # The call never ran.
    assert not any(m.get("role") == "tool" for m in history)
    assert all(m.get("role") != "assistant" for m in history)
    assert _leak_free(*posts)


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
def test_quoted_exact_incident_fixture_is_delivered(tmp_path, monkeypatch, backend):
    """The equivalent text quoted in a fence is delivered whole and marked done."""
    calls, posts, reactions, _history = _leak_harness(
        tmp_path, monkeypatch, backend, [_provider_reply(_QUOTED_EXACT_INCIDENT_REPLY)],
    )

    assert len(calls) == 1
    assert "".join(posts) == _QUOTED_EXACT_INCIDENT_REPLY
    assert reactions == {"white_check_mark"}


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
def test_quoted_exact_incident_fixture_still_dispatches(tmp_path, monkeypatch, backend):
    """Quoted markup beside a real call is content, so the call runs."""
    _write_note(tmp_path)
    calls, _posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, backend,
        [_provider_reply(_QUOTED_EXACT_INCIDENT_REPLY, "tool_calls", _READ_CALL),
         _provider_reply("Done.")],
    )

    assert len(calls) == 2
    assert any(m.get("role") == "tool" and "hello from the file" in str(m.get("content"))
               for m in history)
    assert reactions == {"white_check_mark"}


# ---------------------------------------------------------------------------
# The bare-``<`` flood through the runner and the Slack adapter
#
# The user-visible outcome is pinned here: one terminal failure notice, the
# tool work that already completed kept, and the flooded reply absent from both
# Slack and the saved history.
# ---------------------------------------------------------------------------


def _flood_free_history(history):
    """Assistant prose saved for the thread, which must never hold the flood."""
    return [m["content"] for m in history
            if m.get("role") == "assistant" and isinstance(m.get("content"), str)]


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
def test_bare_lt_flood_posts_one_failure_notice(tmp_path, monkeypatch, backend):
    """The flood becomes exactly one ❌ notice, and nothing of it is published."""
    calls, posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, backend, [_provider_reply(_BARE_LT_FLOOD_REPLY)],
    )

    assert len(calls) == (2 if backend == "deepinfra" else 1)
    assert len(posts) == 1
    assert posts[0].startswith("❌ Error:")
    assert "repeating itself" in posts[0]
    assert reactions == {"x"}
    # Not the first chunk of the flood, and not its preambles.
    assert "<" not in posts[0]
    for preamble in _BARE_LT_PREAMBLES:
        assert preamble not in posts[0]
    # Absent from the saved history too.
    assert _flood_free_history(history) == []


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
def test_bare_lt_flood_keeps_completed_tool_work(tmp_path, monkeypatch, backend):
    """The tool round that finished before the flood survives the failed turn."""
    _write_note(tmp_path)
    calls, posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, backend,
        [_provider_reply("Reading the note.", "tool_calls", _READ_CALL),
         _provider_reply(_BARE_LT_FLOOD_REPLY)],
    )

    assert len(calls) == (3 if backend == "deepinfra" else 2)
    assert len(posts) == 1 and posts[0].startswith("❌ Error:")
    assert reactions == {"x"}
    # The completed round is kept: the call and its result.
    assert any(m.get("role") == "tool" and "hello from the file" in str(m.get("content"))
               for m in history)
    assert any(m.get("role") == "assistant" and m.get("tool_calls") for m in history)
    # The flood is not: the only saved prose is the short preamble from the round
    # that completed, and nothing from the flooded one.
    saved = _flood_free_history(history)
    assert saved == ["Reading the note."]
    assert all("<" not in text for text in saved)


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
def test_bare_lt_flood_with_tool_calls_dispatches_none(tmp_path, monkeypatch, backend):
    """A flooded completion that also carries a call runs no part of it."""
    _write_note(tmp_path)
    calls, posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, backend,
        [_provider_reply(_BARE_LT_FLOOD_REPLY, "tool_calls", _READ_CALL)],
    )

    assert len(calls) == 1
    assert len(posts) == 1 and posts[0].startswith("❌ Error:")
    assert reactions == {"x"}
    assert not any(m.get("role") == "tool" for m in history)
    assert _flood_free_history(history) == []


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
def test_quoted_bare_lt_markup_is_delivered(tmp_path, monkeypatch, backend):
    """A reply that *quotes* the markup in a fence is still published whole."""
    calls, posts, reactions, _history = _leak_harness(
        tmp_path, monkeypatch, backend, [_provider_reply(_QUOTED_BARE_LT_MARKUP_REPLY)],
    )

    assert len(calls) == 1
    assert "".join(posts) == _QUOTED_BARE_LT_MARKUP_REPLY
    assert reactions == {"white_check_mark"}


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
def test_fenced_flood_is_delivered_whole(tmp_path, monkeypatch, backend):
    """A flood quoted inside a valid fence is delivered, not withheld.

    The fence excludes its contents from the flood measure. A reply that shows
    the output as evidence is doing what it was asked to do.
    """
    calls, posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, backend, [_provider_reply(_FENCED_BARE_LT_FLOOD_REPLY)],
    )

    assert len(calls) == 1
    assert "".join(posts) == _FENCED_BARE_LT_FLOOD_REPLY
    assert reactions == {"white_check_mark"}
    # The quoted block is preserved in history, not silently stripped.
    assert any(m.get("content") == _FENCED_BARE_LT_FLOOD_REPLY
               for m in history if m.get("role") == "assistant")


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
def test_short_fence_does_not_excuse_an_unquoted_flood(tmp_path, monkeypatch, backend):
    """A valid short fence must not carry an unquoted flood into Slack."""
    calls, posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, backend, [_provider_reply(_SHORT_FENCE_THEN_UNQUOTED_FLOOD)],
    )

    assert len(calls) == (2 if backend == "deepinfra" else 1)
    assert len(posts) == 1
    assert posts[0].startswith("❌ Error:")
    assert "repeating itself" in posts[0]
    assert reactions == {"x"}
    # Neither the flood nor the example reached Slack.
    assert "<" not in posts[0]
    assert _flood_free_history(history) == []


def test_deepinfra_retry_finishes_with_the_previous_tool_result(tmp_path, monkeypatch):
    _write_note(tmp_path)
    calls, posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, "deepinfra",
        [_provider_reply("Reading the note.", "tool_calls", _READ_CALL),
         _provider_reply(_BARE_LT_FLOOD_REPLY), _provider_reply("Finished.")],
    )

    assert len(calls) == 3
    assert calls[1] == calls[2]
    assert sum(row.get("role") == "tool" for row in history) == 1
    assert _flood_free_history(history) == ["Reading the note.", "Finished."]
    assert "".join(posts) == "Reading the note.\nFinished."
    assert reactions == {"white_check_mark"}
    audit = (tmp_path / "sessions" / "thread" / "audit.log").read_text()
    assert '"event": "bare_angle_flood"' in audit
    assert _BARE_LT_PREAMBLES[0] not in audit


@pytest.mark.parametrize("reply", [
    "Punctuation sample:\n" + ">\n" * 120,
    "Short example:\n" + "<\n" * 15,
    "Fenced sample:\n````text\n```\n" + "<\n" * 120 + "````\n",
    "Inline protocol example: ``" + _dsml_leaked_tail() + "``.",
    "Distinct short examples:\n" + "".join(f"Example {i}:\n" + "<\n" * 12 for i in range(10)),
    "Indented code:\n\n" + "    <\n" * 120,
    "Quoted protocol marker:\n> " + _dsml_leaked_tail(),
])
def test_deepinfra_valid_markup_is_delivered_without_a_retry(tmp_path, monkeypatch, reply):
    calls, posts, reactions, history = _leak_harness(
        tmp_path, monkeypatch, "deepinfra", [_provider_reply(reply)],
    )
    assert len(calls) == 1
    assert "".join(posts) == reply.rstrip()
    assert _flood_free_history(history) == [reply]
    assert reactions == {"white_check_mark"}


def test_longer_prose_loop_cannot_mask_bare_angle_flood_with_tool_calls():
    mixed = "Checking the file now.\n" * 121 + "<\n" * 120
    assert "repeating itself" in completion_error("tool_calls", mixed, has_tool_calls=True)


# ---------------------------------------------------------------------------
# Slack adapter status
#
# The reaction is the only signal that distinguishes processing, a failed turn
# and unconfirmed delivery. These pin each outcome so the marking cannot drift.
# ---------------------------------------------------------------------------

def _slack_harness(tmp_path, monkeypatch, *, complete, failing_post=None, raise_error=None):
    posts, reactions = [], set()
    store = SessionStore(str(tmp_path / "sessions"))
    platform = PlatformConfig(session_store=store, agent_id="agentgate")

    class _Runner:
        name = "stub"

        async def run_prompt(self, **kwargs):
            if raise_error is not None:
                raise raise_error
            return await complete(**kwargs)

    async def post(**kwargs):
        if failing_post and len(posts) >= 1:
            raise TimeoutError("simulated Slack timeout")
        posts.append(kwargs["text"])

    async def add_reaction(**kwargs):
        reactions.add(kwargs["name"])

    async def remove_reaction(**kwargs):
        reactions.discard(kwargs["name"])

    monkeypatch.setattr(slack, "app", SimpleNamespace(client=SimpleNamespace(
        chat_postMessage=post, reactions_add=add_reaction, reactions_remove=remove_reaction,
    )))
    return _Runner(), platform, posts, reactions


def _run_slack(tmp_path, monkeypatch, **kwargs):
    runner, platform, posts, reactions = _slack_harness(tmp_path, monkeypatch, **kwargs)
    asyncio.run(slack._run_and_reply(
        runner, platform, "thread", "channel", "hi", str(tmp_path), None, "message",
    ))
    return posts, reactions


def test_delivered_reply_marks_success(tmp_path, monkeypatch):
    async def complete(**kwargs):
        return "done", "session"

    posts, reactions = _run_slack(tmp_path, monkeypatch, complete=complete)
    assert posts == ["done"]
    assert reactions == {"white_check_mark"}


def test_failed_turn_marks_error(tmp_path, monkeypatch):
    async def complete(**kwargs):
        raise RuntimeError("The model reached its output limit")

    posts, reactions = _run_slack(tmp_path, monkeypatch, complete=complete)
    assert len(posts) == 1 and posts[0].startswith("❌ Error:")
    assert reactions == {"x"}


def test_cancellation_marks_octagonal_sign(tmp_path, monkeypatch):
    from runners.base import TaskInterrupted

    async def complete(**kwargs):
        raise TaskInterrupted("cancelled")

    posts, reactions = _run_slack(tmp_path, monkeypatch, complete=complete)
    assert posts == ["🛑 Cancelled."]
    assert reactions == {"octagonal_sign"}


def test_unsent_reply_marks_warning_without_reposting(tmp_path, monkeypatch):
    """A transport failure after the first chunk must not repost the answer."""
    long_reply = "x" * (slack.CHUNK * 2)

    async def complete(**kwargs):
        return long_reply, "session"

    posts, reactions = _run_slack(tmp_path, monkeypatch, complete=complete, failing_post=True)
    # The first chunk reached Slack; the second raised. Nothing is reposted.
    assert posts == [long_reply[:slack.CHUNK]]
    assert reactions == {"warning"}


# ---------------------------------------------------------------------------
# Loop shapes end to end through each runner and the Slack adapter
#
# The detector is unit-tested above; these confirm the two shapes actually reach
# the user as exactly one failure notice, and that nothing was published.
# ---------------------------------------------------------------------------

_LOOP_CASES = {
    "original loop shape": _LOOPING_SHAPES["one sentence, one per line"],
    "run-on repeated sentence": _LOOPING_SHAPES["one sentence, no line breaks"],
}


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
@pytest.mark.parametrize("shape", _LOOP_CASES)
def test_loop_posts_one_failure_notice_through_runner(tmp_path, monkeypatch, backend, shape):
    slack_posts, reactions, model_calls = [], set(), []
    reply = _LOOP_CASES[shape]

    async def complete(**kwargs):
        model_calls.append(kwargs)
        message = {"role": "assistant", "content": reply, "tool_calls": None}
        return {"choices": [{"message": message, "finish_reason": "stop"}]}

    async def post(**kwargs):
        slack_posts.append(kwargs["text"])

    async def add_reaction(**kwargs):
        reactions.add(kwargs["name"])

    async def remove_reaction(**kwargs):
        reactions.discard(kwargs["name"])

    monkeypatch.setattr(slack, "app", SimpleNamespace(client=SimpleNamespace(
        chat_postMessage=post, reactions_add=add_reaction, reactions_remove=remove_reaction,
    )))

    session_store = SessionStore(str(tmp_path / "sessions"))
    platform = PlatformConfig(session_store=session_store, agent_id="agentgate")
    runner = _runner_for(backend, monkeypatch, complete)
    prompt = "Audit the patch."
    asyncio.run(slack._run_and_reply(
        runner, platform, "thread", "channel", prompt, str(tmp_path), None, "message",
    ))

    assert len(model_calls) == 1
    assert len(slack_posts) == 1
    assert slack_posts[0].startswith("❌ Error:")
    assert "repeating itself" in slack_posts[0]
    assert reactions == {"x"}
    # The looping reply itself is never published.
    assert reply.split("\n")[0] not in slack_posts[0]
    history = JsonFileHistoryStore.for_runner(session_store.base, runner.name).load("thread")
    assert any(message.get("content") == prompt for message in history)
    assert all(message.get("role") != "assistant" for message in history)


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
def test_structured_report_is_delivered_through_runner(tmp_path, monkeypatch, backend):
    """The same path must still publish a report that repeats one verdict."""
    slack_posts, reactions = [], set()

    async def complete(**kwargs):
        message = {"role": "assistant", "content": _STRUCTURED_REPORT, "tool_calls": None}
        return {"choices": [{"message": message, "finish_reason": "stop"}]}

    async def post(**kwargs):
        slack_posts.append(kwargs["text"])

    async def add_reaction(**kwargs):
        reactions.add(kwargs["name"])

    async def remove_reaction(**kwargs):
        reactions.discard(kwargs["name"])

    monkeypatch.setattr(slack, "app", SimpleNamespace(client=SimpleNamespace(
        chat_postMessage=post, reactions_add=add_reaction, reactions_remove=remove_reaction,
    )))

    session_store = SessionStore(str(tmp_path / "sessions"))
    platform = PlatformConfig(session_store=session_store, agent_id="agentgate")
    runner = _runner_for(backend, monkeypatch, complete)
    asyncio.run(slack._run_and_reply(
        runner, platform, "thread", "channel", "Review it.", str(tmp_path), None, "message",
    ))

    assert "".join(slack_posts) == _STRUCTURED_REPORT
    assert reactions == {"white_check_mark"}


# ---------------------------------------------------------------------------
# First turn through the real @mention handler
#
# A first turn used to post "✅ Session active" unconditionally after the turn,
# so a model failure showed ❌ on the message and ✅ underneath it. The session
# instructions now ride on the opening message and the terminal reaction is the
# only outcome signal.
# ---------------------------------------------------------------------------

def _first_turn_harness(tmp_path, monkeypatch, reply=None, error=None, delivery_error=False):
    """Register the real handler against stubs and return a runner to trigger it."""
    posts, reactions = [], set()
    store = SessionStore(str(tmp_path / "sessions"))

    async def chat_postMessage(**kwargs):
        if delivery_error:
            raise TimeoutError("simulated Slack timeout")
        posts.append(kwargs["text"])

    async def reactions_add(**kwargs):
        reactions.add(kwargs["name"])

    async def reactions_remove(**kwargs):
        reactions.discard(kwargs["name"])

    class _FakeApp:
        def __init__(self):
            self.client = SimpleNamespace(
                chat_postMessage=chat_postMessage,
                reactions_add=reactions_add,
                reactions_remove=reactions_remove,
            )

        def event(self, _name):
            def register(fn):
                self.handler = fn
                return fn
            return register

    fake_app = _FakeApp()
    monkeypatch.setattr(slack, "app", fake_app)

    class _Runner:
        name = "stub"

        def __init__(self):
            self.calls = 0

        async def run_prompt(self, **kwargs):
            self.calls += 1
            if error is not None:
                raise error
            return reply, "session"

    runner = _Runner()
    from core import commands as commands_module
    monkeypatch.setattr(commands_module, "_runner", runner, raising=False)
    slack._register_handlers(PlatformConfig(session_store=store, agent_id="agentgate"))
    return fake_app.handler, runner, posts, reactions


def _first_turn_event():
    # No thread_ts: this is the first message in the thread, which is what
    # pushes the handler down the session-start path.
    return {
        "text": "<@U123> audit the patch",
        "ts": "1000.1",
        "channel": "C1",
        "user": "U123",
    }


def test_first_turn_success_marks_check_and_announces_nothing_extra(tmp_path, monkeypatch):
    handler, runner, posts, reactions = _first_turn_harness(
        tmp_path, monkeypatch, reply="All good.",
    )
    asyncio.run(handler(_first_turn_event(), say=None))

    assert runner.calls == 1
    # Opening message (with the session instructions), then the reply. Nothing
    # after the reply announces success.
    assert len(posts) == 2
    assert posts[-1] == "All good."
    assert "Commands:" in posts[0]
    assert "Tag me in this thread to continue." in posts[0]
    assert not any("Session active" in text for text in posts)
    assert reactions == {"white_check_mark"}


def test_first_turn_model_failure_marks_error_without_announcing_success(tmp_path, monkeypatch):
    handler, runner, posts, reactions = _first_turn_harness(
        tmp_path, monkeypatch, error=RuntimeError("The model reached its output limit"),
    )
    asyncio.run(handler(_first_turn_event(), say=None))

    assert runner.calls == 1
    assert len(posts) == 2
    assert posts[-1].startswith("❌ Error:")
    assert not any("✅ Session active" in text for text in posts)
    # No success marker survives anywhere in the thread.
    assert reactions == {"x"}


def test_first_turn_unconfirmed_delivery_marks_warning(tmp_path, monkeypatch):
    handler, runner, posts, reactions = _first_turn_harness(
        tmp_path, monkeypatch, reply="All good.", delivery_error=True,
    )
    asyncio.run(handler(_first_turn_event(), say=None))

    assert runner.calls == 1
    # The opening message could not be delivered either; nothing was posted.
    assert posts == []
    assert reactions == {"warning"}


# ---------------------------------------------------------------------------
# New regressions end to end through each runner and the Slack adapter
# ---------------------------------------------------------------------------

_DELIVERABILITY_CASES = {
    "varied opening then a loop": (_VARIED_OPENING_THEN_LOOP, "loop"),
    "30 headings, same verdict": (_HEADED_SERVICE_REPORT, "report"),
    "one heading then a loop": (_ONE_HEADING_THEN_LOOP, "loop"),
}


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
@pytest.mark.parametrize("case", _DELIVERABILITY_CASES)
def test_runner_and_slack_deliverability(tmp_path, monkeypatch, backend, case):
    """A loop becomes one failure notice; a report arrives intact and complete."""
    reply, expected = _DELIVERABILITY_CASES[case]
    slack_posts, reactions, model_calls = [], set(), []

    async def complete(**kwargs):
        model_calls.append(kwargs)
        message = {"role": "assistant", "content": reply, "tool_calls": None}
        return {"choices": [{"message": message, "finish_reason": "stop"}]}

    async def post(**kwargs):
        slack_posts.append(kwargs["text"])

    async def add_reaction(**kwargs):
        reactions.add(kwargs["name"])

    async def remove_reaction(**kwargs):
        reactions.discard(kwargs["name"])

    monkeypatch.setattr(slack, "app", SimpleNamespace(client=SimpleNamespace(
        chat_postMessage=post, reactions_add=add_reaction, reactions_remove=remove_reaction,
    )))

    session_store = SessionStore(str(tmp_path / "sessions"))
    platform = PlatformConfig(session_store=session_store, agent_id="agentgate")
    runner = _runner_for(backend, monkeypatch, complete)
    prompt = "Review the services."
    asyncio.run(slack._run_and_reply(
        runner, platform, "thread", "channel", prompt, str(tmp_path), None, "message",
    ))

    assert len(model_calls) == 1
    if expected == "loop":
        assert len(slack_posts) == 1
        assert slack_posts[0].startswith("❌ Error:")
        assert "repeating itself" in slack_posts[0]
        assert reactions == {"x"}
        # Neither the usable opening nor the flood reaches Slack.
        assert "retry helper" not in slack_posts[0]
        assert "Let me check the next file." not in slack_posts[0]
    else:
        # The whole report is delivered: every heading is present and in order.
        assert "".join(slack_posts) == reply
        assert all(f"## {name}" in "".join(slack_posts) for name in _COMPONENTS)
        assert reactions == {"white_check_mark"}

    history = JsonFileHistoryStore.for_runner(session_store.base, runner.name).load("thread")
    assert any(message.get("content") == prompt for message in history)


# ---------------------------------------------------------------------------
# Incident replay and structured reports, end to end
#
# The incident produced four Slack posts from one provider response. These run
# the same shape through each runner and count what actually reached Slack.
# ---------------------------------------------------------------------------

_SERVICE_VERDICT = (
    "The service is healthy: no critical issues were found, the latency budget "
    "holds, and the error rate is within the agreed envelope."
)

_END_TO_END_CASES = {
    "incident irregular loop": (_irregular_phrase_loop(520), "loop"),
    "30 headings, repeated verdict": (
        "\n".join(f"## {name}\n{_SERVICE_VERDICT}" for name in _COMPONENTS), "report"
    ),
    "30 headings, verdict plus detail": (
        "\n".join(f"## {name}\n{_SERVICE_VERDICT} Verified the endpoints." for name in _COMPONENTS),
        "report",
    ),
    "one heading, sustained loop": ("## Auth\n" + "\n".join([_SERVICE_VERDICT] * 30), "loop"),
}


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
@pytest.mark.parametrize("case", _END_TO_END_CASES)
def test_end_to_end_delivery(tmp_path, monkeypatch, backend, case):
    reply, expected = _END_TO_END_CASES[case]
    slack_posts, reactions, model_calls = [], set(), []

    async def complete(**kwargs):
        model_calls.append(kwargs)
        message = {"role": "assistant", "content": reply, "tool_calls": None}
        return {"choices": [{"message": message, "finish_reason": "stop"}]}

    async def post(**kwargs):
        slack_posts.append(kwargs["text"])

    async def add_reaction(**kwargs):
        reactions.add(kwargs["name"])

    async def remove_reaction(**kwargs):
        reactions.discard(kwargs["name"])

    monkeypatch.setattr(slack, "app", SimpleNamespace(client=SimpleNamespace(
        chat_postMessage=post, reactions_add=add_reaction, reactions_remove=remove_reaction,
    )))

    session_store = SessionStore(str(tmp_path / "sessions"))
    platform = PlatformConfig(session_store=session_store, agent_id="agentgate")
    runner = _runner_for(backend, monkeypatch, complete)
    asyncio.run(slack._run_and_reply(
        runner, platform, "thread", "channel", "Review it.", str(tmp_path), None, "message",
    ))

    assert len(model_calls) == 1
    if expected == "loop":
        # One failed-turn notice, not the four chunks the incident posted.
        assert len(slack_posts) == 1
        assert slack_posts[0].startswith("❌ Error:")
        assert "repeating itself" in slack_posts[0]
        assert reactions == {"x"}
        # None of the looping body reached Slack.
        assert "Let me inspect the module." not in slack_posts[0]
        assert _SERVICE_VERDICT not in slack_posts[0]
    else:
        assert "".join(slack_posts) == reply
        assert all(f"## {name}" in "".join(slack_posts) for name in _COMPONENTS)
        assert reactions == {"white_check_mark"}
