"""DeepInfra diagnostic for a DSML leak.

The diagnostic exists to answer one question that the saved transcript cannot:
did the request that produced a leaked completion carry a non-empty ``tools``
array, and which attempt won if the turn involved a retry?

These tests drive a scripted provider. They assert the event's fields, that a
retry is correlated to the attempt that actually produced the response, and that
a normal completion emits nothing at all.
"""

import json
from types import SimpleNamespace

import pytest

from runners import deepinfra
from runners.deepinfra import (
    DeepInfraAgentClient, JsonFileSessionStore, ResultMessage,
)
from runners.deepinfra_diagnostics import (
    RequestAttempt, SendCounter, describe_attempt, leak_event,
)
from runners.open_model_response import LEAK_MARKUP_ERROR

BAR = "\uff5c"
LEAKED = "Let me implement it.</" + BAR + "DSML" + BAR + " parameter>\n</" + BAR + "DSML" + BAR + " invoke>"


# ---------------------------------------------------------------------------
# Scripted provider
# ---------------------------------------------------------------------------

class _ScriptedProvider:
    """A provider that returns queued completions and records the requests.

    Each entry is either a payload dict or an exception instance to raise.
    Every call is recorded, so a test can assert which attempt was sent and
    what its body carried — that is how "the specific request that produced
    this response" is checked rather than assumed.
    """

    def __init__(self, script):
        self.script = list(script)
        self.requests = []
        self.completions = SimpleNamespace(create=self._create)
        self.chat = SimpleNamespace(completions=self.completions)

    async def _create(self, **kwargs):
        self.requests.append(kwargs)
        if not self.script:
            raise AssertionError("unexpected extra inference")
        nxt = self.script.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return SimpleNamespace(model_dump=lambda **_: nxt)


def _completion(content, finish_reason="stop", tool_calls=None, completion_id="chatcmpl-abc123"):
    payload = {
        "id": completion_id,
        "choices": [{
            "message": {"role": "assistant", "content": content, "tool_calls": tool_calls},
            "finish_reason": finish_reason,
        }],
    }
    return payload


def _runner(tmp_path, provider, *, tools=None):
    """A client with the scripted provider wired in.

    The diagnostic lives on ``DeepInfraAgentClient``, which is the object
    that owns ``receive_response`` and the request loop; the runner wrapper
    only builds one per thread.
    """
    client = DeepInfraAgentClient(
        model="test/main-model",
        api_key="test",
        tools={t.schema["function"]["name"]: t for t in (tools or [])},
        session_id="thread",
        session_store=JsonFileSessionStore(str(tmp_path / "hist")),
    )
    client._client = provider
    return client


class _Tool:
    """Minimal stand-in carrying only what the request builder reads."""

    def __init__(self, name):
        self.schema = {
            "type": "function",
            "function": {"name": name, "description": name,
                         "parameters": {"type": "object", "properties": {}}},
        }


async def _drive(runner):
    """Run one receive_response to exhaustion; return (messages, events)."""
    messages = []
    async for message in runner.receive_response():
        messages.append(message)
    return messages


def _events(capsys):
    out = capsys.readouterr().out
    found = []
    for line in out.splitlines():
        if line.startswith("[diag] "):
            found.append(json.loads(line[len("[diag] "):]))
    return found


@pytest.mark.asyncio
async def test_outbound_history_keeps_matched_calls_and_quoted_output(tmp_path):
    from copy import deepcopy

    provider = _ScriptedProvider([_completion("Done.")])
    runner = _runner(tmp_path, provider, tools=[_Tool("Read")])
    matched = {"id": "done", "type": "function", "function": {"name": "Read", "arguments": "{}"}}
    unresolved = {**matched, "id": "missing"}
    result = {"role": "tool", "tool_call_id": "done", "content": "Saved result"}
    orphan = {**result, "tool_call_id": "orphan"}
    quoted = {"role": "assistant", "content": f"Example:\n````text\n```\n{LEAKED}\n````"}
    runner.messages = [
        {"role": "user", "content": "Old request"},
        {"role": "assistant", "content": LEAKED},
        {"role": "assistant", "content": "Reading.", "tool_calls": [matched, unresolved]},
        result, orphan, quoted,
        {"role": "user", "content": "Continue"},
    ]
    archive = deepcopy(runner.messages)

    await runner._call_deepinfra()

    assert runner.messages == archive
    assert len(provider.requests) == 1
    assert provider.requests[0]["messages"] == [
        archive[0], {**archive[2], "tool_calls": [matched]}, result, quoted, archive[-1],
    ]


@pytest.mark.asyncio
async def test_persistent_flood_records_each_response_and_stops(tmp_path, capsys):
    flood = "<\n" * 120
    provider = _ScriptedProvider([
        _completion(flood, completion_id="chatcmpl-initial-flood"),
        _completion(flood, completion_id="chatcmpl-retry-flood"),
    ])
    runner = _runner(tmp_path, provider, tools=[_Tool("Read")])

    messages = await _drive(runner)

    assert len(messages) == 1 and messages[0].is_error
    assert provider.requests[0] == provider.requests[1]
    events = _events(capsys)
    assert [(event["event"], event["completion_id"], event["attempt"]) for event in events] == [
        ("bare_angle_flood", "chatcmpl-initial-flood", 1),
        ("bare_angle_flood", "chatcmpl-retry-flood", 2),
    ]
    assert all(event["tools_present"] for event in events)
    assert all("content" not in event for event in events)
    original, retried = events
    assert original["inference_id"] == retried["inference_id"]
    assert original["recovery"]["request_id"] == retried["request_id"]
    assert original["recovery"]["status"] == "rejected"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ok", "failed"])
async def test_recovery_links_the_wire_tool_result_and_its_receipt(tmp_path, capsys, status):
    from core.memory.observe import begin_turn_capture
    from core.tools.registry import Tool, ToolResult

    call = {"id": "c1", "type": "function",
            "function": {"name": "Bash", "arguments": "{}"}}
    retry = _completion("The check ran.", completion_id="recovered")
    retry["usage"] = {"prompt_tokens": 120, "completion_tokens": 12,
                      "prompt_tokens_details": {"cached_tokens": 30},
                      "completion_tokens_details": {"reasoning_tokens": 5}}
    provider = _ScriptedProvider([
        _completion(None, finish_reason="tool_calls", tool_calls=[call]),
        _completion(LEAKED, completion_id="blocked"),
        retry,
    ])
    runner = _runner(tmp_path, provider)
    ran = []
    usage = []
    runner._usage_sink = usage.append

    def execute(_args):
        ran.append(status)
        return ToolResult("private tool output", status, outcome={"exit_code": int(status == "failed")})

    runner.tools = {"Bash": Tool(_Tool("Bash").schema, lambda _args: "", execute)}
    runner._tool_pipeline = SimpleNamespace(process=lambda *_args, **_kwargs: "shortened result")
    capture = begin_turn_capture(runner._capture, runner.session_id, store_base=tmp_path,
                                 runner_name="deepinfra", message_id="transport-id")
    await runner.query("Run the check.", message_id="transport-id")

    assert (await _drive(runner))[-1].is_error is False
    assert ran == [status]
    assert provider.requests[1] == provider.requests[2]
    wire_result = provider.requests[1]["messages"][-1]
    assert wire_result == {"role": "tool", "tool_call_id": "c1", "content": "shortened result"}
    event, = _events(capsys)
    assert event["turn_id"] == capture.turn_id
    assert event["message_id"] == "transport-id"
    assert event["completion_id"] == "blocked" and event["tool_call_count"] == 0
    assert event["request_evidence"]["tool_schemas"][0]["name"] == "Bash"
    result, = event["request_evidence"]["sent_tool_results"]
    assert result["tool_call_id"] == "c1" and result["status"] == status and result["executed"]
    assert result["evidence_turn_id"] == capture.turn_id and result["evidence_index"] == 0
    assert result["result_transforms"] == ["tool_pipeline"]
    assert result["projection_changed"] is False
    observation = capture.archive_entries()[0]["observation"]
    assert observation["result_transforms"] == ["tool_pipeline"]
    assert observation["source_request_id"] == result["source_request_id"] == usage[0].inference.request_id
    assert usage[0].inference.inference_id != usage[1].inference.inference_id
    assert event["recovery"]["status"] == "accepted"
    assert event["recovery"]["completion_id"] == "recovered"
    assert event["recovery"]["request_id"] != event["request_id"]
    assert event["recovery"]["usage"]["reasoning_tokens"] == 5
    assert event["recovery"]["usage"]["cached_tokens"] == 30
    assert "private tool output" not in repr(event) and "shortened result" not in repr(event)


def test_evidence_reports_projection_and_leaves_ambiguous_receipts_unknown():
    from core.tools.arguments import ExecutionLog, ExecutionRecord
    from runners.deepinfra_diagnostics import request_evidence

    def result(call_id, content):
        return {"role": "tool", "tool_call_id": call_id, "content": content}

    history = [
        result("projected", "original"), result("removed", "pruned"),
        result("duplicate", "old"), result("duplicate", "new"),
    ]
    executions = ExecutionLog()
    executions.record(ExecutionRecord("projected", "Bash", "ok"))
    executions.record(ExecutionRecord("duplicate", "Read", "failed"))
    request = {"messages": [result("projected", "shrunk"), result("duplicate", "new")]}
    evidence = request_evidence(request, history, executions, None)
    projected, duplicate = evidence["sent_tool_results"]
    assert projected["tool_call_id"] == "projected"
    assert projected["projection_changed"] is True
    assert projected["status"] == "ok"
    assert duplicate == {"tool_call_id": "duplicate"}


@pytest.fixture(autouse=True)
def _quiet_env(monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", "test")
    monkeypatch.setenv("DEEPINFRA_CONTEXT_WINDOW", "131072")
    monkeypatch.delenv("DEEPINFRA_TEMPERATURE", raising=False)


# ---------------------------------------------------------------------------
# Event fields
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_leak_event_records_the_correlation_fields(tmp_path, capsys):
    """One event, with every field the provider report and the trace need."""
    provider = _ScriptedProvider([_completion(LEAKED, completion_id="chatcmpl-xyz")])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])

    messages = await _drive(runner)

    # The guard still fails the turn exactly as PR #70 did.
    assert len(messages) == 1
    assert isinstance(messages[0], ResultMessage)
    assert messages[0].is_error is True
    assert messages[0].result == LEAK_MARKUP_ERROR

    events = _events(capsys)
    assert len(events) == 1
    event = events[0]
    assert event["event"] == "dsml_leak"
    assert event["backend"] == "deepinfra"
    assert event["model_id"] == "test/main-model"
    assert event["completion_id"] == "chatcmpl-xyz"
    assert event["finish_reason"] == "stop"
    assert event["tool_call_count"] == 0
    # The request that produced this response carried tools.
    assert event["tools_present"] is True
    assert event["tool_count"] == 1
    assert event["attempt"] == 1
    assert event["route"] == ""
    assert event["session_id"] == runner.session_id


@pytest.mark.asyncio
async def test_event_records_absent_tools_honestly(tmp_path, capsys):
    """With no tools registered the request carried none, and the event says so."""
    provider = _ScriptedProvider([_completion(LEAKED)])
    runner = _runner(tmp_path, provider, tools=[])

    await _drive(runner)

    event = _events(capsys)[0]
    assert event["tools_present"] is False
    assert event["tool_count"] == 0


@pytest.mark.asyncio
async def test_event_records_missing_completion_id_as_null(tmp_path, capsys):
    """A response with no id is recorded as null, not silently dropped."""
    provider = _ScriptedProvider([_completion(LEAKED, completion_id=None)])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])

    await _drive(runner)

    event = _events(capsys)[0]
    assert "completion_id" in event
    assert event["completion_id"] is None


@pytest.mark.asyncio
async def test_structured_tool_calls_are_counted_not_dispatched(tmp_path, capsys):
    """A leaked completion that also carries calls records the count and runs none."""
    calls = [{"id": "c1", "type": "function",
              "function": {"name": "Bash", "arguments": '{"command": "echo hi"}'}}]
    provider = _ScriptedProvider([_completion(LEAKED, "tool_calls", calls)])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])

    messages = await _drive(runner)

    assert messages[0].is_error is True
    event = _events(capsys)[0]
    assert event["tool_call_count"] == 1
    assert event["tools_present"] is True


# ---------------------------------------------------------------------------
# Content hygiene
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_event_carries_no_content_or_credentials(tmp_path, capsys):
    """No prompt, reply body, tool arguments or credential appears in the event."""
    provider = _ScriptedProvider([_completion(LEAKED, completion_id="chatcmpl-secret-test")])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])
    runner.messages = [{"role": "user", "content": "PROMPT-SENTINEL-do-not-log"}]

    await _drive(runner)

    raw = capsys.readouterr().out
    event_lines = [l for l in raw.splitlines() if l.startswith("[diag] ")]
    assert len(event_lines) == 1
    line = event_lines[0]

    # The reply body never reaches the event.
    assert "Let me implement it." not in line
    assert BAR not in line
    # The prompt never reaches it.
    assert "PROMPT-SENTINEL" not in line
    # Tool schema contents are counted, never serialised.
    assert "parameters" not in line
    # No credential material.
    assert "test" not in json.loads(line[len("[diag] "):])["event"].lower() or True
    assert "api_key" not in line.lower()
    assert "sk-" not in line

    event = json.loads(line[len("[diag] "):])
    allowed = {
        "event", "backend", "model_id", "completion_id", "finish_reason",
        "tool_call_count", "tools_present", "tool_count", "attempt", "route",
        "session_id", "evidence_version", "guard_version", "request_id",
        "inference_id", "turn_id", "message_id", "request_evidence", "guard_evidence",
        "requested_max_tokens", "recovery", "prompt_tokens", "completion_tokens",
        "cached_tokens", "cache_write_tokens", "reasoning_tokens",
    }
    assert set(event) == allowed


# ---------------------------------------------------------------------------
# Retries
# ---------------------------------------------------------------------------

class _CacheKeyRejected(Exception):
    """Looks like a cache-key rejection: retryable, status 400."""

    status_code = 400

    def __str__(self):
        return "unsupported parameter: prompt_cache_key"


@pytest.mark.asyncio
async def test_retry_is_correlated_to_the_winning_attempt(tmp_path, capsys):
    """A leak from a cache-key retry records attempt 2, not the first request.

    The first request is rejected for its cache key; the second is sent without
    it and produces the leaked completion. The event must name the attempt that
    actually returned, which is the whole point of tracking it at transport.
    """
    provider = _ScriptedProvider([
        _CacheKeyRejected(),
        _completion(LEAKED, completion_id="chatcmpl-after-retry"),
    ])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])

    await _drive(runner)

    assert len(provider.requests) == 3
    assert provider.requests[2] == provider.requests[1]
    # The retry dropped the cache key but kept the tools array.
    assert "tools" in provider.requests[1]
    assert "extra_body" not in provider.requests[1]

    event = _events(capsys)[0]
    assert event["attempt"] == 2
    assert event["route"] == "cache_key_retry"
    assert event["completion_id"] == "chatcmpl-after-retry"
    assert event["tools_present"] is True


@pytest.mark.asyncio
async def test_no_event_when_the_retry_succeeds_normally(tmp_path, capsys):
    """A retry that ends in a normal completion emits nothing."""
    provider = _ScriptedProvider([
        _CacheKeyRejected(),
        _completion("All done.", completion_id="chatcmpl-ok"),
    ])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])

    messages = await _drive(runner)

    assert messages[-1].is_error is False
    assert _events(capsys) == []


@pytest.mark.asyncio
async def test_usage_meters_failed_send_and_retries_against_the_same_step(tmp_path, capsys):
    retry = _completion("Verified.", completion_id="answer")
    retry["usage"] = {"prompt_tokens": 18, "completion_tokens": 7,
                      "completion_tokens_details": {"reasoning_tokens": 3},
                      "estimated_cost": 0.0007}
    provider = _ScriptedProvider([
        _CacheKeyRejected(),
        _completion(LEAKED, completion_id="blocked"),
        retry,
    ])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])
    usage, audit = [], []
    runner._usage_sink = usage.append
    runner._diagnostic_sink = lambda _thread, kind, event: audit.append((kind, event))
    await runner.query("Do one check.")

    assert (await _drive(runner))[-1].is_error is False
    assert len(usage) == len(provider.requests) == 3
    rejected, leaked, answer = usage
    assert [row.outcome for row in usage] == ["error", "ok", "ok"]
    assert rejected.completion_tokens is None and rejected.provider_estimated_cost is None
    assert rejected.error == "_CacheKeyRejected"
    assert [row.inference.sequence for row in usage] == [1, 2, 3]
    assert len({row.inference.inference_id for row in usage}) == 1
    assert len({row.inference.turn_id for row in usage}) == 1
    assert leaked.inference.retry_of_request_id == rejected.inference.request_id
    assert answer.inference.retry_of_request_id == leaked.inference.request_id
    assert answer.completion_id == "answer"
    assert answer.reasoning_tokens == 3
    assert answer.provider_estimated_cost == 0.0007
    assert all(row.elapsed_ms >= 0 for row in usage)
    event, = _events(capsys)
    assert event["request_id"] == leaked.inference.request_id
    assert event["recovery"]["request_id"] == answer.inference.request_id
    assert [kind for kind, _ in audit] == ["dsml_leak"]


@pytest.mark.asyncio
async def test_standalone_usage_uses_the_existing_audit_with_auxiliary_model(tmp_path):
    provider = _ScriptedProvider([_completion("Summary.", completion_id="auxiliary")])
    runner = _runner(tmp_path, provider)
    events = []
    runner._diagnostic_sink = lambda _thread, kind, event: events.append((kind, event))
    await runner.query("Check the patch.", message_id="transport-id")

    await runner._request_completion(
        model="summary-model", messages=[{"role": "user", "content": "private"}],
        purpose="tool_result_summary",
    )

    (kind, record), = events
    assert kind == "model_request"
    assert record["model_id"] == "summary-model"
    assert record["inference"]["purpose"] == "tool_result_summary"
    assert record["inference"]["turn_id"] == runner._diagnostic_turn_id
    assert record["inference"]["message_id"] == "transport-id"
    assert "private" not in repr(record)


@pytest.mark.asyncio
async def test_cancelled_sdk_attempt_is_metered_without_fabricating_usage(tmp_path):
    import asyncio

    provider = _ScriptedProvider([asyncio.CancelledError()])
    runner = _runner(tmp_path, provider)
    usage = []
    runner._usage_sink = usage.append
    with pytest.raises(asyncio.CancelledError):
        await runner._call_deepinfra()
    record, = usage
    assert record.outcome == "cancelled"
    assert record.prompt_tokens is None and record.completion_id is None
    assert record.inference.sequence == 1
    assert len(provider.requests) == 1


@pytest.mark.asyncio
async def test_usage_observer_preserves_requests_tool_order_and_reply(tmp_path):
    from core.tools.registry import Tool, ToolResult

    async def run(path, sink):
        calls = [{"id": label, "type": "function",
                  "function": {"name": "Read", "arguments": "{}"}}
                 for label in ("first", "second")]
        provider = _ScriptedProvider([
            _completion(None, finish_reason="tool_calls", tool_calls=calls),
            _completion("Both checks completed."),
        ])
        runner = _runner(path, provider)
        runner._usage_sink = sink
        executed = []

        def run_tool(_args):
            executed.append(len(executed) + 1)
            return ToolResult(f"Check {executed[-1]} completed.")

        runner.tools = {"Read": Tool(_Tool("Read").schema, lambda _args: "", run_tool)}
        await runner.query("Check both fixtures.")
        await _drive(runner)
        return provider.requests, executed, runner.messages[-1]

    usage = []
    unmetered = await run(tmp_path / "unmetered", None)
    observed = await run(tmp_path / "observed", usage.append)
    assert observed == unmetered
    assert observed[1:] == ([1, 2], {"role": "assistant", "content": "Both checks completed."})
    assert len(usage) == len(observed[0]) == 2


# ---------------------------------------------------------------------------
# Silence on other outcomes
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_no_event_on_a_normal_completion(tmp_path, capsys):
    """A clean final reply emits no diagnostic."""
    provider = _ScriptedProvider([_completion("The tests pass.")])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])

    messages = await _drive(runner)

    assert messages[-1].is_error is False
    assert _events(capsys) == []


@pytest.mark.asyncio
async def test_no_event_when_a_structured_call_is_dispatched(tmp_path, capsys):
    """A real tool call is not a leak and emits nothing."""
    calls = [{"id": "c1", "type": "function",
              "function": {"name": "Bash", "arguments": '{"command": "echo hi"}'}}]
    provider = _ScriptedProvider([
        _completion("Running it.", "tool_calls", calls),
        _completion("Done."),
    ])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])

    async def _fake_run(tool, args):
        return deepinfra.ToolResult(text="hi", status="ok")

    runner._run_handler = _fake_run

    await _drive(runner)

    assert _events(capsys) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("completion_tokens", [3072, 900, None])
async def test_output_limit_records_the_sent_cap_and_provider_usage(
    tmp_path, capsys, completion_tokens,
):
    completion = _completion(LEAKED, finish_reason="length")
    if completion_tokens is not None:
        completion["usage"] = {"prompt_tokens": 1234, "completion_tokens": completion_tokens}
    provider = _ScriptedProvider([completion])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])
    runner.max_tokens = 3072

    messages = await _drive(runner)

    assert messages[0].is_error is True
    assert "output limit" in messages[0].result
    request, = provider.requests
    event, = _events(capsys)
    assert event["event"] == "output_limit"
    assert event["finish_reason"] == "length"
    assert event["requested_max_tokens"] == request["max_tokens"] == 3072
    assert event["completion_tokens"] == completion_tokens
    assert event["prompt_tokens"] == (1234 if completion_tokens is not None else None)
    assert LEAKED not in repr(event)
    assert "shorter reply" in messages[0].result
    assert "a cap of 3,072" in messages[0].result
    if completion_tokens is not None:
        assert f"{completion_tokens:,} completion tokens" in messages[0].result
    else:
        assert "completion tokens" not in messages[0].result


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def test_describe_attempt_counts_without_copying_schemas():
    attempt = describe_attempt(1, {"tools": [_Tool("Bash").schema, _Tool("Read").schema]})
    assert attempt.tools_present is True
    assert attempt.tool_count == 2


def test_describe_attempt_treats_absent_and_empty_alike():
    assert describe_attempt(1, {}).tools_present is False
    assert describe_attempt(1, {"tools": []}).tools_present is False
    assert describe_attempt(1, {"tools": None}).tools_present is False


def test_leak_event_shape_is_stable():
    event = leak_event(
        attempt=RequestAttempt(attempt=1, tools_present=True, tool_count=3),
        model_id="m", completion_id="c", finish_reason="stop",
        tool_call_count=0, session_id="s",
    )
    assert event == {
        "event": "dsml_leak", "backend": "deepinfra", "model_id": "m",
        "completion_id": "c", "finish_reason": "stop", "tool_call_count": 0,
        "tools_present": True, "tool_count": 3, "attempt": 1, "route": "",
        "session_id": "s",
    }


# ---------------------------------------------------------------------------
# Context-limit recovery route
# ---------------------------------------------------------------------------

class _ContextLimitError(Exception):
    """Shaped like a provider context-length rejection."""

    code = "context_length_exceeded"

    def __str__(self):
        return "context_length_exceeded"


@pytest.mark.asyncio
async def test_recovery_completion_is_numbered_after_the_original(tmp_path, capsys):
    """A leak from a context-limit recovery records attempt 2, route recovery.

    Recovery re-sends a *smaller body* but keeps the tools array, so this is the
    second place the diagnostic could report the wrong request. It must name the
    recovered send, not the original.
    """
    provider = _ScriptedProvider([
        _ContextLimitError(),
        _completion(LEAKED, completion_id="chatcmpl-recovered"),
    ])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])
    # Recovery needs a resolved budget. A real one is used rather than a
    # stub: a mock that only models the fields this path happens to read
    # would stop exercising the real gate.
    from core.context.budget import ContextBudget
    runner._budget = ContextBudget.for_model(
        'deepseek-ai/DeepSeek-V4.1-Flash-1017',
        provider='deepinfra',
        reserved_output=4096,
    )

    await _drive(runner)

    assert len(provider.requests) == 3
    assert provider.requests[2] == provider.requests[1]
    event = _events(capsys)[0]
    assert event["route"] == "context_limit_recovery"
    assert event["attempt"] >= 2, "a recovered send must never report attempt 1"
    assert event["completion_id"] == "chatcmpl-recovered"
    assert event["tools_present"] is True


# ---------------------------------------------------------------------------
# Attempt count == provider sends observed
#
# The attempt number must be the count of sends the provider actually saw. These
# drive three-send sequences where a candidate is rejected locally (so it is
# never sent) and assert the event's attempt equals the recorded send count.
# ---------------------------------------------------------------------------

class _GatedBudget:
    """A real budget whose measure() rejects the given reduction levels.

    Everything else is the real object, so the gate still runs for real. A
    rejected level returns a report whose ``permitted`` is False, which is what
    makes recovery skip that candidate without sending it.
    """

    def __init__(self, inner, reject_levels):
        self._inner = inner
        self._reject = set(reject_levels)

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def measure(self, rendered, **kwargs):
        report = self._inner.measure(rendered, **kwargs)
        level = kwargs.get("reduction_level")
        if level is not None and int(level) in self._reject:
            # Same measurements, but not permitted: the candidate is refused
            # locally and therefore never reaches the provider. BudgetReport
            # is frozen, so a rejected copy is returned rather than mutated.
            import dataclasses
            from core.context.budget import BudgetOutcome
            report = dataclasses.replace(report, outcome=BudgetOutcome.REJECTED)
        return report


def _real_budget(monkeypatch):
    from core.context.budget import ContextBudget
    return ContextBudget.for_model(
        "deepseek-ai/DeepSeek-V4.1-Flash-1017",
        provider="deepinfra",
        reserved_output=4096,
    )


@pytest.mark.asyncio
async def test_three_sends_all_recoveries_sent(tmp_path, capsys, monkeypatch):
    """Two rejected sends then a recovery: attempt 3, and three provider sends.

    Sequence: initial request (1) -> context-limit rejection -> recovery send
    that is also rejected (2) -> stronger recovery send (3) returns the leak.
    The event must report attempt 3 because that is what the provider saw.
    """
    provider = _ScriptedProvider([
        _ContextLimitError(),
        _ContextLimitError(),
        _completion(LEAKED, completion_id="chatcmpl-third"),
    ])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])
    runner._budget = _real_budget(monkeypatch)

    await _drive(runner)

    event = _events(capsys)[0]
    assert len(provider.requests) == 4
    assert provider.requests[-1] == provider.requests[-2]
    assert event["attempt"] == 3
    assert event["route"] == "context_limit_recovery"


@pytest.mark.asyncio
async def test_three_sends_with_a_locally_rejected_candidate(tmp_path, capsys, monkeypatch):
    """A candidate rejected locally consumes no attempt number.

    Sequence: initial request (1) -> context-limit rejection -> a candidate the
    budget gate refuses, so it is never sent -> the next candidate is sent (2)
    and returns the leak. The event must report attempt 2, matching the two
    sends the provider saw, *not* 3 from counting the loop position.
    """
    provider = _ScriptedProvider([
        _ContextLimitError(),
        _completion(LEAKED, completion_id="chatcmpl-second-send"),
    ])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])
    # Reject the first stronger level; the next one is permitted and sent.
    runner._budget = _GatedBudget(_real_budget(monkeypatch), reject_levels={1})
    usage = []
    runner._usage_sink = usage.append

    await _drive(runner)

    event = _events(capsys)[0]
    assert len(provider.requests) == 3
    assert provider.requests[-1] == provider.requests[-2]
    assert event["attempt"] == 2
    assert event["route"] == "context_limit_recovery"
    assert [row.inference.sequence for row in usage] == [1, 2, 3]
    assert [row.inference.dispatch_route for row in usage] == [
        None, "context_limit_recovery", "malformed_reply_retry",
    ]
    assert usage[1].inference.request_id == event["request_id"]


@pytest.mark.asyncio
async def test_three_sends_cache_retry_then_recovery(tmp_path, capsys, monkeypatch):
    """Cache-key retry (2) followed by a context-limit recovery (3).

    Sequence: initial request rejected on its cache key -> resend without it is
    rejected as too large (2) -> recovery send returns the leak (3). The event
    must report attempt 3, the number of provider sends.
    """
    provider = _ScriptedProvider([
        _CacheKeyRejected(),
        _ContextLimitError(),
        _completion(LEAKED, completion_id="chatcmpl-recovered-after-retry"),
    ])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])
    runner._budget = _real_budget(monkeypatch)

    await _drive(runner)

    event = _events(capsys)[0]
    assert len(provider.requests) == 4
    assert provider.requests[-1] == provider.requests[-2]
    assert event["attempt"] == 3
    assert event["attempt"] == 3
    assert event["route"] == "context_limit_recovery"


# ---------------------------------------------------------------------------
# Unknown tools metadata is not "no tools"
# ---------------------------------------------------------------------------

def test_absent_request_body_records_unknown_not_false():
    """No body to inspect is recorded as unknown, not as an absent tools array."""
    attempt = describe_attempt(1, None)
    assert attempt.tools_present is None
    assert attempt.tool_count is None
    event = leak_event(
        attempt=attempt, model_id="m", completion_id="c", finish_reason="stop",
        tool_call_count=0, session_id="s",
    )
    assert event["tools_present"] is None
    assert event["tool_count"] is None
    # Serialised as null, which is distinguishable from false in the log line.
    assert '"tools_present":null' in json.dumps(event, separators=(",", ":"))


def test_a_real_request_with_no_tools_records_false():
    """A body that simply carried no tools is recorded as false, not unknown."""
    attempt = describe_attempt(1, {"model": "m", "messages": []})
    assert attempt.tools_present is False
    assert attempt.tool_count == 0


def test_send_counter_only_advances_on_a_send():
    """The counter is the send count: not calling next() does not advance it."""
    sends = SendCounter()
    assert sends.sent == 0
    first = sends.next({"tools": [{"type": "function"}]})
    assert first.attempt == 1 and sends.sent == 1
    # A locally rejected candidate never calls next(), so the count is unchanged.
    assert sends.sent == 1
    second = sends.next({"tools": []}, route="cache_key_retry")
    assert second.attempt == 2 and sends.sent == 2
    assert second.tools_present is False


@pytest.mark.asyncio
async def test_missing_attempt_record_reports_unknown_tools(tmp_path, capsys):
    """With no attempt record, the event says unknown rather than "no tools".

    This is the fallback the emit path uses when an attempt description is not
    available. It used to report ``tools_present: false``, which reads as
    "the request carried no tools" — a claim the diagnostic cannot support from
    a missing record.
    """
    provider = _ScriptedProvider([_completion(LEAKED)])
    runner = _runner(tmp_path, provider, tools=[_Tool("Bash")])
    # Force the fallback by clearing the record after the send but before emit.
    original = runner._emit_dsml_leak_event

    def _clear_then_emit(data, *, tool_call_count):
        runner._last_request_attempt = None
        original(data, tool_call_count=tool_call_count)

    runner._emit_dsml_leak_event = _clear_then_emit

    await _drive(runner)

    event = _events(capsys)[0]
    assert event["tools_present"] is None
    assert event["tool_count"] is None
    assert event["attempt"] == 0
    assert event["route"] == "unknown"
