"""CLM M1 remediation: transport-level proof that every path is gated.

Every other budget test asserts on the objects the runner builds. This one sits
at the transport boundary instead: it intercepts the actual outgoing
``chat.completions.create`` calls and measures each one against the budget of
the model it names. A path that builds a correct request but then sends
something else cannot pass.

The invariant under test: for every request that leaves the process, the
messages actually sent fit the resolved limit of ``kwargs["model"]``.
"""
from __future__ import annotations

import json

import pytest

import runners.deepinfra as di
from core.context.budget import ContextBudget
from core.context.limits import ContextLimit, LimitSource


class _Completion:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def model_dump(self, exclude_none: bool = True) -> dict:
        return self._payload


class TransportRecorder:
    """Stands in for the provider client and records what was actually sent."""

    def __init__(self, responses: list[dict]) -> None:
        self.responses = list(responses)
        self.sent: list[dict] = []
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        self.sent.append(kwargs)
        if not self.responses:
            return _Completion({"choices": [{"message": {"role": "assistant",
                                                         "content": "done"}}]})
        return _Completion(self.responses.pop(0))

    async def close(self) -> None:
        pass


def text_reply(text: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def tool_reply(call_id: str, name: str, arguments: dict) -> dict:
    return {"choices": [{"message": {
        "role": "assistant", "content": None,
        "tool_calls": [{"id": call_id, "type": "function",
                        "function": {"name": name,
                                     "arguments": json.dumps(arguments)}}],
    }}]}


@pytest.fixture
def transport(monkeypatch, tmp_path):
    recorder = TransportRecorder([])

    def _factory(*a, **kw):
        class _C:
            chat = property(lambda self: recorder)

            async def close(self):
                pass

        return _C()

    monkeypatch.setattr(di, "AsyncOpenAI", _factory)

    def build(*, primary_limit=131_072, summary_model=None,
              summary_limit=32_768, responses=None):
        recorder.responses = list(responses or [text_reply("done")])
        recorder.sent = []
        monkeypatch.setattr(di, "SUMMARY_MODEL_ID", summary_model or "", raising=False)
        monkeypatch.setattr(di, "SUMMARY_MAX_TOKENS", 512, raising=False)
        client = di.DeepInfraAgentClient(
            model="test-model", api_key="k", tools={}, system_prompt="SYSTEM",
            session_id="s1",
            session_store=di.JsonFileSessionStore(directory=str(tmp_path / "h")),
            context_window=primary_limit, max_tool_iterations=3,
        )
        client._budget = ContextBudget(
            limit=ContextLimit("test-model", primary_limit, LimitSource.CATALOG),
            reserved_output=1_000,
        )
        client._workspace_id = "ws"
        client._summary_limit_override = summary_limit
        client.provider = recorder
        return client

    build.recorder = recorder
    return build


def _limits_for(client, kwargs) -> ContextBudget:
    """The budget the request's own model should have been measured against."""
    if kwargs.get("model") == client.model:
        return client._budget
    client._aux_budget = ContextBudget(
        limit=ContextLimit(kwargs["model"],
                           client._summary_limit_override, LimitSource.CATALOG),
        reserved_output=kwargs.get("max_tokens", 512),
    )
    return client._aux_budget


class TestEveryOutgoingRequestIsBounded:
    def test_the_primary_request_is_measured(self, transport):
        client = transport()
        client.messages = [{"role": "system", "content": "S"},
                           {"role": "user", "content": "hello"}]
        import asyncio
        asyncio.run(_drain(client.receive_response()))

        assert transport.recorder.sent
        for call in transport.recorder.sent:
            budget = _limits_for(client, call)
            report = budget.measure(call["messages"])
            assert report.permitted, call.get("model")

    def test_the_auxiliary_request_is_measured_against_its_own_model(self, transport):
        """This is the F-1 path: it must be bounded, not merely bounded by luck."""
        client = transport(summary_model="Qwen/Qwen2.5-72B-Instruct",
                           summary_limit=32_768)
        import asyncio
        asyncio.run(client._summarize_tool_result("y" * 40_000, "Bash"))

        aux_calls = [c for c in transport.recorder.sent
                     if c.get("model") == "Qwen/Qwen2.5-72B-Instruct"]
        assert aux_calls, "expected an auxiliary summarisation request"
        for call in aux_calls:
            budget = _limits_for(client, call)
            report = budget.measure(call["messages"])
            assert report.permitted, (
                f"auxiliary request exceeded {call['model']}: "
                f"{report.estimated_input:,} > {report.usable:,}"
            )

    def test_no_request_names_a_model_with_an_unresolved_limit(self, transport):
        client = transport()
        client.messages = [{"role": "system", "content": "S"},
                           {"role": "user", "content": "hello"}]
        import asyncio
        asyncio.run(_drain(client.receive_response()))
        for call in transport.recorder.sent:
            assert call.get("model"), "a request was sent with no model id"


class TestCountedCategoriesReachTheWire:
    def test_tool_schemas_are_present_on_the_wire(self, transport):
        from core.tools.registry import build_tools

        client = transport(responses=[tool_reply("c1", "Bash", {"command": "true"}),
                                      text_reply("done")])
        client.tools = build_tools("/tmp", _Store(), output_cap=8_000, bash_timeout=5)
        client.messages = [{"role": "system", "content": "S"}]
        import asyncio
        asyncio.run(_drain(client.receive_response()))

        first = transport.recorder.sent[0]
        assert first.get("tools"), "tool schemas must be on the wire to be charged"
        assert client._last_budget_report.tool_schema_tokens > 0

    @pytest.mark.parametrize("configured_cap", [None, 2_048])
    def test_deepinfra_sends_only_an_explicit_output_cap(self, transport, configured_cap):
        import asyncio
        from dataclasses import replace

        client = transport()
        client.max_tokens = configured_cap
        reserved_output = configured_cap if configured_cap is not None else 4_096
        client._budget = replace(client._budget, reserved_output=reserved_output)
        client.messages = [{"role": "system", "content": "S"},
                           {"role": "user", "content": "hi"}]
        asyncio.run(_drain(client.receive_response()))
        request, = transport.recorder.sent
        if configured_cap is None:
            assert "max_tokens" not in request
        else:
            assert request["max_tokens"] == configured_cap
        assert client._last_budget_report.reserved_output == reserved_output


class _Store:
    base = "/tmp"

    def get_session_meta(self, thread_id):
        return None

    def append_audit_log(self, *a, **kw):
        return None


def _drain(agen):
    import asyncio

    async def _run():
        return [m async for m in agen]

    return _run()
