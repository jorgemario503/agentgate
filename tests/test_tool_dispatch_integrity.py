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
    def test_a_text_only_handler_records_no_structured_verdict(
        self, module, nick, monkeypatch, tmp_path
    ):
        """A plain handler supplies no outcome, and none may be invented.

        ``SpyTool`` is a bare handler: no ``execute``, so no ``ToolResult`` of
        its own. The runner wraps its string, and the wrapper must say "no
        verdict" rather than defaulting to ``"ok"`` — otherwise a consumer
        reading the status treats "ERROR: …" prose as a success.

        DeepInfra-only: it is the only runner that consumes these records
        (`failure_index`). Fireworks and Local still default the wrapper to
        ``"ok"``; nothing reads it there, so the marker is applied where it has
        a consumer rather than left half-applied across three runners.
        """
        from core.tools.arguments import TEXT_ONLY_STATUS
        if module is not di:
            pytest.skip("structured status is only consumed on DeepInfra")
        client, _ = _make(
            module, monkeypatch, tmp_path,
            [tool_reply("c1", "Write", '{"file_path": "t.py", "content": "x"}'),
             text_reply("done")],
        )
        client.tools = {"Write": SpyTool().tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        rec = client._executions.last()
        assert rec is not None
        assert rec.status == TEXT_ONLY_STATUS, (
            f"{nick}: a text-only handler must not be recorded as a verdict"
        )
        assert rec.executed is True, "the handler did run"

    def test_a_successful_call_is_marked_ok(self, module, nick, monkeypatch, tmp_path):
        """A tool that returns a structured outcome is recorded as a verdict."""
        from core.tools.registry import Tool, ToolResult, _tool_schema

        def execute(args):
            return ToolResult(text="ran", status="ok")

        client, _ = _make(
            module, monkeypatch, tmp_path,
            [tool_reply("c1", "Write", '{"file_path": "t.py", "content": "x"}'),
             text_reply("done")],
        )
        client.tools = {"Write": Tool(
            schema=_tool_schema("Write", "write",
                                {"file_path": {"type": "string"},
                                 "content": {"type": "string"}},
                                ["file_path", "content"]),
            handler=lambda a: execute(a).text,
            execute=execute,
        )}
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


def _batch(*path_args, prefix="c"):
    """One assistant message carrying several Edit calls.

    ``prefix`` keeps call ids unique across turns. Two batches in one session
    that both used ``c1..cN`` made a later turn's results look like they
    already answered the earlier turn's calls.
    """
    return {"choices": [{"message": {
        "role": "assistant", "content": None,
        "tool_calls": [
            {"id": f"{prefix}{i + 1}", "type": "function",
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


# ---------------------------------------------------------------------------
# Review follow-up: persistence, per-turn budget, and the executed flag
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("module,nick", RUNNERS)
class TestInterruptedBatchIsPersisted:
    """A stopped batch must survive a restart, not just live in memory.

    Before this, the guard ended the turn by yielding a terminal ResultMessage
    and returning — the only exit path in the loop that did not call
    ``session_store.save``. Every other path already saved (the completion-error
    path, the no-tool-calls path). So the skipped results existed only in
    memory: a process restart, or a fresh client on the same session, reopened
    a transcript whose assistant message announced calls that had no results.
    """

    def test_the_stopped_transcript_is_on_disk(self, module, nick,
                                              monkeypatch, tmp_path):
        client, _ = _make(module, monkeypatch, tmp_path, [
            _batch(*[{"file_path": "a.py", "old_string": "x", "new_string": "y"}] * 5),
            text_reply("done"),
        ])
        tool, _calls = _edit_tool()
        client.tools = {"Edit": tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        saved = module.JsonFileSessionStore(directory=str(tmp_path / "h")).load("s1")
        assert saved, f"{nick}: nothing was persisted for the stopped turn"
        calls = [tc["id"] for m in saved
                 if m.get("role") == "assistant" and m.get("tool_calls")
                 for tc in m["tool_calls"]]
        results = [m.get("tool_call_id") for m in saved if m.get("role") == "tool"]
        assert calls, f"{nick}: no tool calls in the persisted transcript"
        assert sorted(calls) == sorted(results), (
            f"{nick}: persisted transcript has unpaired calls — "
            f"calls={calls} results={results}"
        )

    def test_a_fresh_client_resumes_without_a_graceful_disconnect(
        self, module, nick, monkeypatch, tmp_path
    ):
        """The strongest form: no disconnect(), just a new client on the session."""
        client, _ = _make(module, monkeypatch, tmp_path, [
            _batch(*[{"file_path": "a.py", "old_string": "x", "new_string": "y"}] * 5),
            text_reply("done"),
        ])
        tool, _calls = _edit_tool()
        client.tools = {"Edit": tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())
        # Deliberately no client.disconnect().

        resumed, provider = _make(module, monkeypatch, tmp_path, [text_reply("resumed")])
        resumed.tools = {}
        resumed.messages = [{"role": "system", "content": "S"}]

        class _NoStore:
            """Resume into the SAME history directory, without re-creating it."""
            base = str(tmp_path)
            def get_session_meta(self, thread_id=None): return None
            def append_audit_log(self, *a, **kw): return None

        history = module.JsonFileSessionStore(directory=str(tmp_path / "h"))
        resumed.session_store = history
        resumed.connect_ok = True
        import asyncio
        asyncio.run(resumed.connect())

        # What a provider would validate on the next request.
        calls = [tc["id"] for m in resumed.messages
                 if m.get("role") == "assistant" and m.get("tool_calls")
                 for tc in m["tool_calls"]]
        results = [m.get("tool_call_id") for m in resumed.messages
                   if m.get("role") == "tool"]
        assert calls, f"{nick}: resumed session lost the tool calls"
        missing = [c for c in calls if c not in results]
        assert missing == [], f"{nick}: resumed with unanswered calls {missing}"

    def test_skipped_handlers_never_run_on_resume(self, module, nick,
                                                  monkeypatch, tmp_path):
        client, _ = _make(module, monkeypatch, tmp_path, [
            _batch(*[{"file_path": "a.py", "old_string": "x", "new_string": "y"}] * 5),
            text_reply("done"),
        ])
        tool, calls = _edit_tool()
        client.tools = {"Edit": tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        from core.tools.arguments import MAX_IDENTICAL_FAILURES
        assert len(calls) == MAX_IDENTICAL_FAILURES, (
            f"{nick}: {len(calls)} handler invocations, expected the limit"
        )


@pytest.mark.parametrize("module,nick", RUNNERS)
class TestRetryBudgetIsPerTurn:
    """The three-failure limit is a per-turn budget, not a session lifetime cap.

    The tracker is created once per client and only reset by a *success*, so a
    turn that hit the limit left the counter sitting at the limit. The next user
    turn began already exhausted: the first failure tripped the guard and the
    model got no retry at all, for the whole life of the session.
    """

    def test_a_new_turn_gets_a_fresh_budget(self, module, nick,
                                            monkeypatch, tmp_path):
        same = {"file_path": "a.py", "old_string": "x", "new_string": "y"}
        # NOTE: the guard ENDS turn one, so it never consumes a closing text
        # reply. Queue only what is actually read: batch, then the next turn's
        # batch. Adding a text reply between them would shift the queue and
        # make turn two read a no-tool-calls reply instead of its batch.
        client, _ = _make(module, monkeypatch, tmp_path, [
            _batch(*[same] * 3, prefix="a"),
            _batch(*[same] * 3, prefix="b"),
        ])
        tool, calls = _edit_tool()
        client.tools = {"Edit": tool}
        client.messages = [{"role": "system", "content": "S"}]
        client.max_tool_iterations = 10

        from core.tools.arguments import MAX_IDENTICAL_FAILURES
        import asyncio

        asyncio.run(client.query("turn one"))
        drain(client.receive_response())
        after_turn_one = len(calls)
        assert after_turn_one == MAX_IDENTICAL_FAILURES, nick

        asyncio.run(client.query("turn two"))
        drain(client.receive_response())

        # The same operation, retried in a new turn, must get the full budget.
        retried = len(calls) - after_turn_one
        assert retried == MAX_IDENTICAL_FAILURES, (
            f"{nick}: new turn got {retried} attempts, expected "
            f"{MAX_IDENTICAL_FAILURES} — the streak leaked across turns"
        )

    def test_the_limit_still_holds_within_one_turn(self, module, nick,
                                                   monkeypatch, tmp_path):
        same = {"file_path": "a.py", "old_string": "x", "new_string": "y"}
        client, _ = _make(module, monkeypatch, tmp_path, [
            _batch(*[same] * 5), text_reply("done"),
        ])
        tool, calls = _edit_tool()
        client.tools = {"Edit": tool}
        client.messages = [{"role": "system", "content": "S"}]
        client.max_tool_iterations = 10

        from core.tools.arguments import MAX_IDENTICAL_FAILURES
        import asyncio
        asyncio.run(client.query("one turn"))
        drain(client.receive_response())

        assert len(calls) == MAX_IDENTICAL_FAILURES, (
            f"{nick}: the per-turn bound did not hold"
        )


@pytest.mark.parametrize("module,nick", RUNNERS)
class TestExecutedFlagIsRecorded:
    """``executed`` must say whether dispatch happened, not default to True.

    ``_record_execution`` defaults ``executed`` to True and every call site
    omitted it, so a call refused during validation — no handler, no side
    effect — was recorded exactly like one that ran and failed.
    """

    def test_a_validation_refusal_is_recorded_as_not_executed(
        self, module, nick, monkeypatch, tmp_path
    ):
        client, _ = _make(module, monkeypatch, tmp_path, [
            tool_reply("c1", "Write", '{"file_path": "t.py"}'),
            text_reply("done"),
        ])
        spy = SpyTool()
        client.tools = {"Write": spy.tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        rec = client._executions.last()
        assert rec is not None, nick
        assert rec.failure_kind == "missing_required", nick
        assert rec.executed is False, (
            f"{nick}: refused call recorded as executed; no handler ran"
        )
        assert spy.calls == [], nick

    def test_a_handler_that_ran_and_failed_is_recorded_as_executed(
        self, module, nick, monkeypatch, tmp_path
    ):
        client, _ = _make(module, monkeypatch, tmp_path, [
            _batch({"file_path": "a.py", "old_string": "x", "new_string": "y"}),
            text_reply("done"),
        ])
        tool, calls = _edit_tool()
        client.tools = {"Edit": tool}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        assert calls, f"{nick}: handler did not run"
        rec = client._executions.last()
        assert rec is not None, nick
        assert rec.status == "failed", nick
        assert rec.executed is True, (
            f"{nick}: executed failure recorded as not-executed"
        )

    def test_an_unknown_tool_is_recorded_as_not_executed(self, module, nick,
                                                        monkeypatch, tmp_path):
        client, _ = _make(module, monkeypatch, tmp_path, [
            tool_reply("c1", "Nonesuch", '{"x": "y"}'),
            text_reply("done"),
        ])
        client.tools = {}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        rec = client._executions.last()
        assert rec is not None, nick
        assert rec.failure_kind == "unknown_tool", nick
        assert rec.executed is False, nick


# ---------------------------------------------------------------------------
# The runner's real `failure_index` wiring
# ---------------------------------------------------------------------------

class TestFailureIndexUsesDispatchRecords:
    """`failure_index` must read the record that *dispatch* created.

    The other structured-evidence tests build an `ExecutionLog` by hand. This
    one drives a real DeepInfra turn so the record comes from
    `_record_execution` at the point the tool message is appended, then calls
    the tool the model would call and asserts what it reports.

    DeepInfra-only: it is the only runner that builds `failure_index`.
    """

    def test_a_successful_command_quoting_an_error_is_not_listed(
        self, monkeypatch, tmp_path
    ):
        """Exit code 0 wins over error-shaped output, via dispatch's record."""
        from core.tools.registry import Tool, ToolResult, _tool_schema

        client, _ = _make(di, monkeypatch, tmp_path, [
            tool_reply("c1", "Bash", json.dumps({"command": "pytest"})),
            text_reply("done"),
        ])

        def execute(args):
            # A real pass whose output quotes an error from a fixture.
            return ToolResult(
                text="1 passed\n[fixture] error: expected 2 got 3",
                status="ok", outcome={"status": "ok", "exit_code": 0},
            )

        client.tools = {"Bash": Tool(
            schema=_tool_schema("Bash", "bash",
                                {"command": {"type": "string"}}, ["command"]),
            handler=lambda a: execute(a).text,
            execute=execute,
        )}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        # The record dispatch wrote, and nothing hand-built.
        rec = client._executions.last()
        assert rec is not None and rec.status == "ok"

        from core.context.projection import FailureIndex, build_failure_records
        from core.tools.registry import _make_failure_index
        records = build_failure_records(
            client.messages, session_id="s1", workspace_id="w",
            executions=client._executions,
        )
        out = _make_failure_index(lambda: FailureIndex(records))(
            {"query": "", "limit": 5})
        assert "No consolidated failures" in out

    def test_a_text_only_handler_error_is_listed_through_the_wiring(
        self, monkeypatch, tmp_path
    ):
        """The regression this fix exists for, proven through dispatch.

        A plain handler returning ``"ERROR: ..."`` used to be wrapped with the
        default ``status="ok"``, so ``failure_index`` reported no failure at
        all. Hand-built records would not catch that — the defect is in what
        dispatch *writes*, so this test uses the record dispatch created.
        """
        from core.tools.registry import Tool, _tool_schema

        client, _ = _make(di, monkeypatch, tmp_path, [
            tool_reply("c1", "tool_result_read",
                       json.dumps({"artifact_id": "clm:deadbeef"})),
            text_reply("done"),
        ])
        client.tools = {"tool_result_read": Tool(
            schema=_tool_schema("tool_result_read", "retrieve",
                                {"artifact_id": {"type": "string"}},
                                ["artifact_id"]),
            # No `execute`: a text-only handler, like the real one.
            handler=lambda a: "ERROR: artifact not accessible for this session.",
        )}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        from core.tools.arguments import TEXT_ONLY_STATUS
        rec = client._executions.last()
        assert rec is not None
        assert rec.status == TEXT_ONLY_STATUS, (
            f"dispatch recorded {rec.status!r} for a text-only handler; its "
            f"default 'ok' would suppress a real error"
        )

        from core.context.projection import FailureIndex, build_failure_records
        from core.tools.registry import _make_failure_index
        records = build_failure_records(
            client.messages, session_id="s1", workspace_id="w",
            executions=client._executions,
        )
        out = _make_failure_index(lambda: FailureIndex(records))(
            {"query": "", "limit": 5})
        assert "recorded failure" in out, (
            f"the handler's ERROR was suppressed by the wiring: {out!r}"
        )

    def test_a_real_failure_is_listed_through_the_wiring(
        self, monkeypatch, tmp_path
    ):
        from core.tools.registry import Tool, ToolResult, _tool_schema

        client, _ = _make(di, monkeypatch, tmp_path, [
            tool_reply("c1", "Edit",
                       json.dumps({"file_path": "a.py",
                                   "old_string": "x", "new_string": "y"})),
            text_reply("done"),
        ])

        def execute(args):
            return ToolResult(text="Could not apply the change.",
                              status="failed", failure_kind="no_match")

        client.tools = {"Edit": Tool(
            schema=_tool_schema("Edit", "edit",
                                {"file_path": {"type": "string"},
                                 "old_string": {"type": "string"},
                                 "new_string": {"type": "string"}},
                                ["file_path", "old_string", "new_string"]),
            handler=lambda a: execute(a).text,
            execute=execute,
        )}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        rec = client._executions.last()
        assert rec is not None and rec.status == "failed", (
            "dispatch must record the handler's structured failure"
        )

        from core.context.projection import FailureIndex, build_failure_records
        from core.tools.registry import _make_failure_index
        records = build_failure_records(
            client.messages, session_id="s1", workspace_id="w",
            executions=client._executions,
        )
        out = _make_failure_index(lambda: FailureIndex(records))(
            {"query": "", "limit": 5})
        assert "recorded failure" in out, (
            f"marker-free real failure not reported through the wiring: {out!r}"
        )


# ---------------------------------------------------------------------------
# Review follow-up: repeat guard vs. outcome provenance; batch-local pairing
# ---------------------------------------------------------------------------

class TestRepeatGuardSurvivesTextOnlyHandlers:
    """Provenance and the guard's verdict are different questions.

    Recording a text-only handler as ``text_only`` (so ``failure_index`` falls
    back to the text) must not make the F3 repeat guard treat a *successful*
    text-only call as a failure. ``lookup_directory`` is text-only and normally
    succeeds, so three of them in one turn looked like a spiral and the turn
    was stopped.
    """

    def test_three_successful_text_only_calls_complete(self, monkeypatch, tmp_path):
        from core.tools.registry import Tool, _tool_schema

        # The SAME lookup three times: identical operations, so the guard's
        # equivalence rule applies and any wrong verdict trips it. Different
        # arguments would be a different operation and would never trip — that
        # would make this test vacuous.
        same = json.dumps({"name": "a"})
        client, _ = _make(di, monkeypatch, tmp_path, [
            tool_reply("c1", "lookup_directory", same),
            tool_reply("c2", "lookup_directory", same),
            tool_reply("c3", "lookup_directory", same),
            text_reply("done"),
        ])
        calls: list[dict] = []

        def handler(args):
            calls.append(args)
            return "/resolved/path"      # a plain string: no structured outcome

        client.tools = {"lookup_directory": Tool(
            schema=_tool_schema("lookup_directory", "dir lookup",
                                {"name": {"type": "string"}}, ["name"]),
            handler=handler,
        )}
        client.messages = [{"role": "system", "content": "S"}]
        client.max_tool_iterations = 10

        messages = drain(client.receive_response())

        assert len(calls) == 3, "all three successful calls must run"
        stopped = [
            m for m in messages
            if type(m).__name__ == "ResultMessage"
            and "failed the same way" in str(m.result or "")
        ]
        assert not stopped, f"the guard stopped healthy calls: {stopped[0].result}"
        # Provenance is still recorded for failure_index's benefit.
        from core.tools.arguments import TEXT_ONLY_STATUS
        assert all(r.status == TEXT_ONLY_STATUS for r in client._executions._records)

    def test_an_error_from_a_text_only_handler_still_reaches_failure_index(
        self, monkeypatch, tmp_path
    ):
        """The guard's ok/not-ok split must not hide a real text-reported error."""
        from core.tools.registry import Tool, _tool_schema

        client, _ = _make(di, monkeypatch, tmp_path, [
            tool_reply("c1", "tool_result_read",
                       json.dumps({"artifact_id": "clm:deadbeef"})),
            text_reply("done"),
        ])
        client.tools = {"tool_result_read": Tool(
            schema=_tool_schema("tool_result_read", "retrieve",
                                {"artifact_id": {"type": "string"}},
                                ["artifact_id"]),
            handler=lambda a: "ERROR: artifact not accessible for this session.",
        )}
        client.messages = [{"role": "system", "content": "S"}]

        drain(client.receive_response())

        from core.context.projection import FailureIndex, build_failure_records
        from core.tools.registry import _make_failure_index
        records = build_failure_records(
            client.messages, session_id="s1", workspace_id="w",
            executions=client._executions,
        )
        out = _make_failure_index(lambda: FailureIndex(records))(
            {"query": "", "limit": 5})
        assert "recorded failure" in out, (
            f"a text-reported error was not surfaced: {out!r}"
        )
