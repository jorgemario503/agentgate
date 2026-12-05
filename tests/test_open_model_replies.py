"""Reply validation through each open-model runner and Slack delivery."""

import asyncio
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
    ],
    ids=[
        "output-limit", "truncated-tool-call", "loop", "empty-final-reply",
        "long-reply", "repeated-code", "unconfirmed-delivery",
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
        if len(model_calls) > 1:
            raise AssertionError("unexpected second inference")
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

    assert len(model_calls) == 1
    assert model_status == [{slack.THINKING_EMOJI}]
    assert delivery_status
    assert all(slack.THINKING_EMOJI in status for status in delivery_status)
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
            assert len(slack_posts) > 1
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


def test_repetition_is_not_checked_when_tools_are_dispatched():
    """A tool call is validated on its own terms; prose is not the verdict."""
    content = _LOOPING_SHAPES["one sentence, no line breaks"]
    assert completion_error("tool_calls", content, has_tool_calls=True) is None


def test_output_limit_wins_over_a_usable_looking_reply():
    assert "output limit" in completion_error("length", "Looks complete.", has_tool_calls=False)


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
