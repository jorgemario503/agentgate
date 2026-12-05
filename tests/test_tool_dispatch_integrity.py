"""CLM M2: the dispatcher refuses invalid calls before execution.

These drive each open-model runner's real tool loop with a scripted provider,
so the assertion is about what the *runner* did, not about the parser in
isolation. The critical property: a handler is never invoked for a call whose
arguments failed validation, so no side effect is possible.

Fireworks and local are included because they shared the identical defect — the
parse function was triplicated verbatim across all three.
"""
from __future__ import annotations

import asyncio
import json

import pytest

import runners.deepinfra as di
import runners.fireworks as fw
import runners.local as lo
from core.tools.arguments import RepeatedFailure
from core.tools.registry import Tool, _tool_schema


class _Completion:
    """Satisfies both transports: DeepInfra calls model_dump(), Fireworks calls
    to_dict(). The local runner reads the dict directly."""

    def __init__(self, payload):
        self._payload = payload

    def model_dump(self, exclude_none=True):
        return self._payload

    def to_dict(self):
        return self._payload


class Scripted:
    """Answers each call from a queue and records the requests."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.sent = []
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        self.sent.append(kwargs)
        if not self.responses:
            return _Completion({"choices": [{"message": {"role": "assistant",
                                                         "content": "done"}}]})
        return _Completion(self.responses.pop(0))

    async def close(self):
        pass


def tool_reply(call_id, name, arguments):
    return {"choices": [{"message": {
        "role": "assistant", "content": None,
        "tool_calls": [{"id": call_id, "type": "function",
                        "function": {"name": name, "arguments": arguments}}],
    }}]}


def text_reply(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


class SpyTool:
    """A tool that records every invocation of its handler."""

    def __init__(self):
        self.calls = []

        def handler(args):
            self.calls.append(args)
            return "ran"

        self.tool = Tool(
            schema=_tool_schema("Write", "write",
                                {"file_path": {"type": "string"},
                                 "content": {"type": "string"}},
                                ["file_path", "content"]),
            handler=handler,
        )


def _spy(name, required):
    """A Tool with the given required keys that only records invocations."""
    calls = []

    def handler(args):
        calls.append(args)
        return "ran"

    tool = Tool(
        schema=_tool_schema(name, name, {k: {"type": "string"} for k in required},
                            required),
        handler=handler,
    )
    tool.calls = calls  # type: ignore[attr-defined]
    return tool


class _HttpStub:
    """Minimal httpx.AsyncClient stand-in for the local runner."""

    def __init__(self, provider):
        self._provider = provider

    async def post(self, path, json=None, **kw):
        payload = await self._provider.create(
            messages=(json or {}).get("messages"))

        class _Resp:
            status_code = 200

            def __init__(self, body):
                self._body = body

            def json(self):
                return self._body

            def raise_for_status(self):
                return None

            @property
            def text(self):
                return ""

        return _Resp(payload.model_dump())

    async def aclose(self):
        return None


def drain(agen):
    async def _run():
        return [m async for m in agen]
    return asyncio.run(_run())


def _make(module, monkeypatch, tmp_path, responses):
    provider = Scripted(responses)

    class _C:
        chat = property(lambda self: provider)

        async def close(self):
            pass

    if module is di:
        monkeypatch.setattr(module, "AsyncOpenAI", lambda *a, **kw: _C())
    elif module is fw:
        monkeypatch.setattr(module, "AsyncOpenAI", lambda *a, **kw: _C())
    else:
        # The local runner talks raw httpx, not the OpenAI SDK.
        client = module.LocalAgentClient(
            name="ollama", model="test-model", base_url="http://localhost/v1",
            tools={}, system_prompt="S", session_id="s1",
            session_store=module.JsonFileSessionStore(directory=str(tmp_path / "h")),
            context_window=131_072, max_tool_iterations=5)
        client._http = _HttpStub(provider)
        client.provider = provider
        return client, provider

    if module is di:
        client = module.DeepInfraAgentClient(
            model="test-model", api_key="k", tools={}, system_prompt="S",
            session_id="s1",
            session_store=module.JsonFileSessionStore(directory=str(tmp_path / "h")),
            context_window=131_072, max_tool_iterations=5)
    elif module is fw:
        client = module.FireworksAgentClient(
            model="test-model", api_key="k", tools={}, system_prompt="S",
            session_id="s1",
            session_store=module.JsonFileSessionStore(directory=str(tmp_path / "h")),
            context_window=131_072, max_tool_iterations=5)
    client.provider = provider
    return client, provider


RUNNERS = [(di, "deepinfra"), (fw, "fireworks"), (lo, "local")]


@pytest.mark.parametrize("module,nick", RUNNERS)
class TestInvalidCallsNeverExecute:
    def test_missing_required_argument_never_reaches_the_handler(
        self, module, nick, monkeypatch, tmp_path
    ):
        client, provider = _make(
            module, monkeypatch, tmp_path,
            [tool_reply("c1", "Write", '{"file_path": "t.py"}'), text_reply("done")],
        )
        spy = SpyTool()
        client.tools = {"Write": spy.tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        assert spy.calls == [], f"{nick}: handler ran on an invalid call"

    def test_malformed_json_never_reaches_the_handler(
        self, module, nick, monkeypatch, tmp_path
    ):
        client, _ = _make(
            module, monkeypatch, tmp_path,
            [tool_reply("c1", "Write", "{not json}"), text_reply("done")],
        )
        spy = SpyTool()
        client.tools = {"Write": spy.tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        assert spy.calls == [], f"{nick}: handler ran on malformed JSON"

    def test_the_model_is_told_what_was_wrong(
        self, module, nick, monkeypatch, tmp_path
    ):
        client, _ = _make(
            module, monkeypatch, tmp_path,
            [tool_reply("c1", "Write", '{"file_path": "t.py"}'), text_reply("done")],
        )
        client.tools = {"Write": SpyTool().tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        tool_msgs = [m for m in client.messages if m.get("role") == "tool"]
        assert tool_msgs, f"{nick}: no tool result recorded"
        body = str(tool_msgs[0]["content"])
        assert "invalid arguments" in body
        assert "content" in body

    def test_a_valid_call_still_executes(self, module, nick, monkeypatch, tmp_path):
        client, _ = _make(
            module, monkeypatch, tmp_path,
            [tool_reply("c1", "Write", '{"file_path": "t.py", "content": "x"}'),
             text_reply("done")],
        )
        spy = SpyTool()
        client.tools = {"Write": spy.tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        assert spy.calls == [{"file_path": "t.py", "content": "x"}]


@pytest.mark.parametrize("module,nick", RUNNERS)
class TestExecutionStatusIsRecorded:
    def test_a_successful_call_is_marked_ok(self, module, nick, monkeypatch, tmp_path):
        client, _ = _make(
            module, monkeypatch, tmp_path,
            [tool_reply("c1", "Write", '{"file_path": "t.py", "content": "x"}'),
             text_reply("done")],
        )
        client.tools = {"Write": SpyTool().tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        rec = client._executions.last()
        assert rec is not None and rec.status == "ok"

    def test_a_rejected_call_is_marked_failed_with_a_kind(
        self, module, nick, monkeypatch, tmp_path
    ):
        client, _ = _make(
            module, monkeypatch, tmp_path,
            [tool_reply("c1", "Write", '{"file_path": "t.py"}'), text_reply("done")],
        )
        client.tools = {"Write": SpyTool().tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        rec = client._executions.last()
        assert rec is not None
        assert rec.status == "failed"
        assert rec.failure_kind == "missing_required"

    def test_provider_messages_carry_no_execution_metadata(
        self, module, nick, monkeypatch, tmp_path
    ):
        """Execution facts must not ride on the provider-facing message."""
        client, _ = _make(
            module, monkeypatch, tmp_path,
            [tool_reply("c1", "Write", '{"file_path": "t.py"}'), text_reply("done")],
        )
        client.tools = {"Write": SpyTool().tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        tool_msgs = [m for m in client.messages if m.get("role") == "tool"]
        assert tool_msgs, f"{nick}: no tool message"
        for message in tool_msgs:
            assert set(message) == {"role", "tool_call_id", "content"}, message

    def test_correlation_ids_are_preserved(self, module, nick, monkeypatch, tmp_path):
        client, _ = _make(
            module, monkeypatch, tmp_path,
            [tool_reply("call-xyz", "Write", '{"file_path": "t.py", "content": "x"}'),
             text_reply("done")],
        )
        client.tools = {"Write": SpyTool().tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        assistant = [m for m in client.messages
                     if m.get("role") == "assistant" and m.get("tool_calls")]
        tool_msgs = [m for m in client.messages if m.get("role") == "tool"]
        assert assistant[0]["tool_calls"][0]["id"] == "call-xyz"
        assert tool_msgs[0]["tool_call_id"] == "call-xyz"


@pytest.mark.parametrize("module,nick", RUNNERS)
class TestRepeatedFailureStopsTheLoop:
    def test_identical_invalid_calls_stop_the_turn(
        self, module, nick, monkeypatch, tmp_path
    ):
        responses = [
            tool_reply("c1", "Write", '{"file_path": "t.py"}'),
            tool_reply("c2", "Write", '{"file_path": "t.py"}'),
            tool_reply("c3", "Write", '{"file_path": "t.py"}'),
            text_reply("should not be reached"),
        ]
        client, provider = _make(module, monkeypatch, tmp_path, responses)
        client.tools = {"Write": SpyTool().tool}
        client.messages = [{"role": "system", "content": "S"}]

        messages = drain(client.receive_response())

        results = [m for m in messages if type(m).__name__ == "ResultMessage"]
        assert results and results[-1].is_error is True
        assert "failed the same way" in (results[-1].result or "")

    def test_a_different_failure_kind_keeps_going(
        self, module, nick, monkeypatch, tmp_path
    ):
        """Debugging must not be strangled: a different failure kind resets.

        Note this is deliberately NOT "differently-malformed calls keep going".
        A refused call carries whatever partial payload the model happened to
        send, so keying equivalence on those arguments would make every
        malformed attempt distinct and no refusal spiral would ever reach the
        bound — the D-4 pattern this guard exists to stop. Refusals of one kind
        therefore count together (covered by
        ``test_identical_invalid_calls_stop_the_turn``); a genuinely different
        failure *kind* is a change of approach and resets.
        """
        responses = [
            tool_reply("c1", "Write", '{"file_path": "a.py"}'),
            tool_reply("c2", "Edit", '{"file_path": "a.py", "old_string": "x"}'),
            tool_reply("c3", "Glob", "{not json}"),
            text_reply("finished"),
        ]
        client, _ = _make(module, monkeypatch, tmp_path, responses)
        client.max_tool_iterations = 10
        client.tools = {
            "Write": SpyTool().tool,
            "Edit": _spy("Edit", ["file_path", "old_string", "new_string"]),
            "Glob": _spy("Glob", ["pattern"]),
        }
        client.messages = [{"role": "system", "content": "S"}]

        messages = drain(client.receive_response())

        results = [m for m in messages if type(m).__name__ == "ResultMessage"]
        assert results[-1].is_error is False, "debugging was cut short"

    def test_differently_broken_refusals_are_still_bounded(
        self, module, nick, monkeypatch, tmp_path
    ):
        """Regression: varying the partial payload must not defeat the bound.

        Before this, equivalence hashed the arguments a refused call carried —
        and a refused call's arguments are whatever fragment was sent. Three
        differently-broken ``Write`` calls produced three "different"
        operations, the streak reset each time, and the loop never stopped.
        """
        responses = [
            tool_reply("c1", "Write", '{"file_path": "a.py"}'),
            tool_reply("c2", "Write", '{"content": "x"}'),
            tool_reply("c3", "Write", '{"file_path": "b.py"}'),
            text_reply("should not be reached"),
        ]
        client, _ = _make(module, monkeypatch, tmp_path, responses)
        client.max_tool_iterations = 10
        spy = SpyTool()
        client.tools = {"Write": spy.tool}
        client.messages = [{"role": "system", "content": "S"}]

        messages = drain(client.receive_response())

        results = [m for m in messages if type(m).__name__ == "ResultMessage"]
        assert results and results[-1].is_error is True
        assert "failed the same way" in (results[-1].result or "")
        # And nothing ran: every one of these was refused before the handler.
        assert spy.calls == [], f"{nick}: a refused call reached the handler"

    def test_a_success_resets_the_streak(self, module, nick, monkeypatch, tmp_path):
        responses = [
            tool_reply("c1", "Write", '{"file_path": "t.py"}'),
            tool_reply("c2", "Write", '{"file_path": "t.py"}'),
            tool_reply("c3", "Write", '{"file_path": "t.py", "content": "ok"}'),
            tool_reply("c4", "Write", '{"file_path": "t.py"}'),
            tool_reply("c5", "Write", '{"file_path": "t.py"}'),
            text_reply("finished"),
        ]
        client, _ = _make(module, monkeypatch, tmp_path, responses)
        # Five tool rounds plus the closing text reply.
        client.max_tool_iterations = 10
        client.tools = {"Write": SpyTool().tool}
        client.messages = [{"role": "system", "content": "S"}]

        messages = drain(client.receive_response())

        results = [m for m in messages if type(m).__name__ == "ResultMessage"]
        assert results[-1].is_error is False, results[-1].result


@pytest.mark.parametrize("module,nick", RUNNERS)
class TestNonBashOutcomeThroughDispatch:
    """F4 must not be Bash-only: an Edit match failure is a structured status."""

    def test_edit_match_failure_is_recorded_as_failed(
        self, module, nick, monkeypatch, tmp_path
    ):
        from core.tools.registry import build_tools

        class _Store:
            base = str(tmp_path)
            def get_session_meta(self, thread_id=None): return None
            def append_audit_log(self, *a, **kw): return None

        target = tmp_path / "a.py"
        target.write_text("hello world")

        client, _ = _make(
            module, monkeypatch, tmp_path,
            [tool_reply("c1", "Edit",
                        json.dumps({"file_path": str(target),
                                    "old_string": "absent",
                                    "new_string": "x"})),
             text_reply("done")],
        )
        client.tools = build_tools(str(tmp_path), _Store(),
                                   output_cap=8_000, bash_timeout=5)
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        rec = client._executions.last()
        assert rec is not None, f"{nick}: no execution record"
        assert rec.status == "failed"
        assert rec.failure_kind == "no_match"
        # And the model still sees the original prose unchanged.
        tool_msgs = [m for m in client.messages if m.get("role") == "tool"]
        assert "old_string not found" in str(tool_msgs[0]["content"])


# ---------------------------------------------------------------------------
# F3 regressions: equivalence is the operation, and a stopped batch stays valid
# ---------------------------------------------------------------------------

def _edit_tool(text="ERROR: old_string not found", kind="no_match"):
    """A Tool whose execute() always fails with one fixed, target-less message.

    This mirrors the real handlers: the prose is generic, so the text alone
    cannot distinguish one target from another.
    """
    from core.tools.registry import Tool, ToolResult, _tool_schema

    calls: list[dict] = []

    def execute(args):
        calls.append(args)
        return ToolResult(text=text, status="failed", failure_kind=kind,
                          outcome={"matches": 0})

    tool = Tool(
        schema=_tool_schema(
            "Edit", "edit",
            {"file_path": {"type": "string"},
             "old_string": {"type": "string"},
             "new_string": {"type": "string"}},
            ["file_path", "old_string", "new_string"],
        ),
        handler=lambda a: execute(a).text,
        execute=execute,
    )
    return tool, calls


def _batch(*path_args):
    """One assistant message carrying several Edit calls."""
    return {"choices": [{"message": {
        "role": "assistant", "content": None,
        "tool_calls": [
            {"id": f"c{i + 1}", "type": "function",
             "function": {"name": "Edit", "arguments": json.dumps(args)}}
            for i, args in enumerate(path_args)
        ],
    }}]}


def _pairing(client):
    """(tool_call ids, result ids) as the provider would see them."""
    calls = [
        tc["id"]
        for m in client.messages
        if m.get("role") == "assistant" and m.get("tool_calls")
        for tc in m["tool_calls"]
    ]
    results = [m.get("tool_call_id") for m in client.messages if m.get("role") == "tool"]
    return calls, results


@pytest.mark.parametrize("module,nick", RUNNERS)
class TestDistinctOperationsAreNotCollapsed:
    """Regression: three different targets tripped the repeat guard.

    The handler's message names no path, so hashing the text made every target
    look like the same failure. Equivalence is now the validated operation.
    """

    def test_different_targets_are_not_equivalent(self, module, nick,
                                                 monkeypatch, tmp_path):
        client, _ = _make(module, monkeypatch, tmp_path, [
            _batch({"file_path": "a.py", "old_string": "x", "new_string": "y"},
                   {"file_path": "b.py", "old_string": "x", "new_string": "y"},
                   {"file_path": "c.py", "old_string": "x", "new_string": "y"},
                   {"file_path": "d.py", "old_string": "x", "new_string": "y"}),
            text_reply("done"),
        ])
        tool, calls = _edit_tool()
        client.tools = {"Edit": tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        # All four are distinct operations, so all four must actually run.
        assert len(calls) == 4, f"{nick}: guard fired on distinct targets"
        assert not any(r.status == "skipped" for r in client._executions._records), nick

    def test_identical_operation_still_stops(self, module, nick,
                                             monkeypatch, tmp_path):
        """The bound must still bite when the call really is being repeated."""
        client, _ = _make(module, monkeypatch, tmp_path, [
            _batch(*[{"file_path": "a.py", "old_string": "x", "new_string": "y"}] * 5),
            text_reply("done"),
        ])
        tool, calls = _edit_tool()
        client.tools = {"Edit": tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        from core.tools.arguments import MAX_IDENTICAL_FAILURES
        assert len(calls) == MAX_IDENTICAL_FAILURES, f"{nick}: bound did not bite"

    def test_the_same_text_different_arguments_are_distinct(self, module, nick,
                                                            monkeypatch, tmp_path):
        """Identical prose, different file: two operations, not one."""
        client, _ = _make(module, monkeypatch, tmp_path, [
            _batch({"file_path": "a.py", "old_string": "x", "new_string": "y"},
                   {"file_path": "a.py", "old_string": "z", "new_string": "w"},
                   {"file_path": "a.py", "old_string": "p", "new_string": "q"}),
            text_reply("done"),
        ])
        tool, calls = _edit_tool()
        client.tools = {"Edit": tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        assert len(calls) == 3, f"{nick}: differing old_string collapsed"


@pytest.mark.parametrize("module,nick", RUNNERS)
class TestStoppedBatchLeavesValidHistory:
    """Regression: stopping mid-batch left a tool_call with no result.

    The assistant message announced every call in the batch. Ending the turn
    after the third left the fourth unanswered, so the *next* provider request
    carried an unmatched ``tool_call`` and was rejected.
    """

    def test_every_tool_call_has_exactly_one_result(self, module, nick,
                                                    monkeypatch, tmp_path):
        client, _ = _make(module, monkeypatch, tmp_path, [
            _batch(*[{"file_path": "a.py", "old_string": "x", "new_string": "y"}] * 5),
            text_reply("done"),
        ])
        tool, _calls = _edit_tool()
        client.tools = {"Edit": tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        calls, results = _pairing(client)
        assert calls, f"{nick}: no tool calls recorded"
        assert sorted(calls) == sorted(results), (
            f"{nick}: unpaired tool calls — calls={calls} results={results}"
        )

    def test_remaining_calls_are_recorded_as_skipped_not_executed(
        self, module, nick, monkeypatch, tmp_path
    ):
        client, _ = _make(module, monkeypatch, tmp_path, [
            _batch(*[{"file_path": "a.py", "old_string": "x", "new_string": "y"}] * 5),
            text_reply("done"),
        ])
        tool, calls = _edit_tool()
        client.tools = {"Edit": tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        from core.tools.arguments import MAX_IDENTICAL_FAILURES
        # The skipped calls never reached the handler.
        assert len(calls) == MAX_IDENTICAL_FAILURES, nick
        skipped = [r for r in client._executions._records if r.status == "skipped"]
        assert skipped, f"{nick}: no skipped records"
        assert all(r.executed is False for r in skipped), nick

    def test_the_skipped_results_say_so(self, module, nick,
                                        monkeypatch, tmp_path):
        client, _ = _make(module, monkeypatch, tmp_path, [
            _batch(*[{"file_path": "a.py", "old_string": "x", "new_string": "y"}] * 5),
            text_reply("done"),
        ])
        tool, _calls = _edit_tool()
        client.tools = {"Edit": tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        texts = [str(m["content"]) for m in client.messages if m.get("role") == "tool"]
        assert any("SKIPPED" in t for t in texts), f"{nick}: {texts}"

    def test_the_next_request_is_well_formed(self, module, nick,
                                             monkeypatch, tmp_path):
        """What the provider validates: no tool_call without a matching result."""
        client, provider = _make(module, monkeypatch, tmp_path, [
            _batch(*[{"file_path": "a.py", "old_string": "x", "new_string": "y"}] * 5),
            text_reply("done"),
        ])
        tool, _calls = _edit_tool()
        client.tools = {"Edit": tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        # The guard ends the turn, so the next request is the caller's, not ours;
        # assert on the history that a subsequent request would be built from.
        calls, results = _pairing(client)
        missing = [c for c in calls if c not in results]
        assert missing == [], f"{nick}: {missing} unanswered in history"
