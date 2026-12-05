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

    def test_different_invalid_calls_keep_going(
        self, module, nick, monkeypatch, tmp_path
    ):
        """Debugging must not be strangled: each distinct failure resets."""
        responses = [
            tool_reply("c1", "Write", '{"file_path": "a.py"}'),
            tool_reply("c2", "Write", '{"content": "x"}'),
            tool_reply("c3", "Write", '{"file_path": "b.py"}'),
            tool_reply("c4", "Write", '{"content": "y"}'),
            text_reply("finished"),
        ]
        client, _ = _make(module, monkeypatch, tmp_path, responses)
        # Five tool rounds plus the closing text reply.
        client.max_tool_iterations = 10
        client.tools = {"Write": SpyTool().tool}
        client.messages = [{"role": "system", "content": "S"}]

        messages = drain(client.receive_response())

        results = [m for m in messages if type(m).__name__ == "ResultMessage"]
        assert results[-1].is_error is False, "debugging was cut short"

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
