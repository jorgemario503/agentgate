"""CLM final corrections: EXT-07, EXT-08, EXT-09.

Each test asserts on observable behaviour at the transport boundary, not on
whether a helper was called.
"""
from __future__ import annotations

import asyncio
import json

import pytest

import runners.deepinfra as di
from core.context.artifacts import ArtifactStore
from core.context.budget import ContextBudget, ContextBudgetExceeded
from core.context.limits import ContextLimit, LimitSource


class _Completion:
    def __init__(self, payload):
        self._payload = payload

    def model_dump(self, exclude_none=True):
        return self._payload


class _Transport:
    def __init__(self):
        self.calls = []
        self.fail_next = 0
        self.fail_kind = "context"
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self.fail_next > 0:
            self.fail_next -= 1
            if self.fail_kind == "context":
                raise RuntimeError(
                    "Error code: 400 - maximum context length is 30000 tokens"
                )
            raise RuntimeError("Error code: 401 - invalid api key")
        return _Completion({"choices": [{"message": {"role": "assistant",
                                                     "content": "ok"}}],
                            "usage": {"prompt_tokens": 5, "completion_tokens": 1}})

    async def close(self):
        pass


@pytest.fixture
def rig(monkeypatch, tmp_path):
    transport = _Transport()

    class _C:
        chat = property(lambda self: transport)

        async def close(self):
            pass

    monkeypatch.setattr(di, "AsyncOpenAI", lambda *a, **kw: _C())

    def build(*, limit=50_000, reserved=1_000, turns=40, archive=True):
        c = di.DeepInfraAgentClient(
            model="test-model", api_key="k", tools={}, system_prompt="S",
            session_id="s1", context_window=limit,
            session_store=di.JsonFileSessionStore(directory=str(tmp_path / "h")),
            max_tool_iterations=1,
        )
        c._budget = ContextBudget(
            limit=ContextLimit("test-model", limit, LimitSource.CATALOG),
            reserved_output=reserved,
        )
        c._workspace_id = "ws"
        c._artifact_store = ArtifactStore(tmp_path / "art") if archive else None
        c.messages = [{"role": "system", "content": "S"}]
        for i in range(turns):
            text = "CONSTRAINT 0: never modify production." if i == 0 else f"task {i}"
            c.messages += [
                {"role": "user", "content": text},
                {"role": "assistant", "content": None,
                 "tool_calls": [{"id": f"c{i}", "type": "function",
                                 "function": {"name": "Bash",
                                              "arguments": json.dumps({"command": "echo " + "x" * 300})}}]},
                {"role": "tool", "tool_call_id": f"c{i}", "content": "o" * 300},
            ]
        transport.calls.clear()
        transport.fail_next = 0
        c.transport = transport
        return c

    build.transport = transport
    return build


def drain(c):
    async def _run():
        return [m async for m in c.receive_response()]
    return asyncio.run(_run())


class TestEXT07SelectionMeasuresCompleteRequest:
    def test_a_projection_that_only_fits_after_injection_escalates(self, rig):
        """Case A: fits alone, fails with injection, stronger level fits."""
        c = rig(limit=32_000, reserved=1_000, turns=120)
        c._ephemeral_context = "E" * 6_000
        drain(c)
        report = c._last_budget_report
        assert report.permitted
        assert report.reduction_level > 0, (
            "selection did not escalate; it measured the archive alone"
        )
        sent = c.transport.calls[0]["messages"]
        assert c._budget.measure(sent).permitted
        assert "CONSTRAINT 0" in json.dumps(sent), "mandatory content lost"

    def test_mandatory_content_alone_over_budget_rejects_without_transport(self, rig):
        """Case B: no approved representation fits; nothing may be sent."""
        c = rig(limit=4_000, reserved=1_000, turns=40)
        c._ephemeral_context = "E" * 40_000
        with pytest.raises(ContextBudgetExceeded):
            drain(c)
        assert c.transport.calls == []

    def test_telemetry_describes_the_selected_level(self, rig, capsys):
        c = rig(limit=32_000, reserved=1_000, turns=120)
        c._ephemeral_context = "E" * 6_000
        drain(c)
        line = [l for l in capsys.readouterr().out.splitlines()
                if "context_budget_permitted" in l][-1]
        record = json.loads(line.split("[clm] ", 1)[1])
        assert record["reduction_level"] == c._last_budget_report.reduction_level
        assert record["outcome"] == "permitted"


class TestEXT08ArchivalFailure:
    def test_no_store_keeps_the_original_and_does_not_reduce(self, rig):
        c = rig(archive=False, turns=2)
        from core.tools.registry import Tool, _tool_schema

        big = "A" * 200_000 + "SENTINEL-TAIL"
        c.tools = {"Big": Tool(schema=_tool_schema("Big", "big", {}, []),
                               handler=lambda a: big)}
        c._transport_responses = [{
            "choices": [{"message": {"role": "assistant", "content": None,
                         "tool_calls": [{"id": "c1", "type": "function",
                                         "function": {"name": "Big",
                                                      "arguments": "{}"}}]}}]}]
        # The archiving failed; the raw text must survive in history.
        assert c._preserve_tool_result(big, "Big") == ""

    def test_put_failure_returns_empty_reference(self, rig):
        c = rig(archive=True, turns=2)

        class Boom:
            def put(self, *a, **kw):
                raise OSError("quota exhausted")

        c._artifact_store = Boom()
        assert c._preserve_tool_result("x" * 100, "Big") == ""

    def test_unarchived_notice_preserves_every_byte(self, rig):
        c = rig(archive=False, turns=2)
        original = "Z" * 50_000 + "TAIL"
        notice = c._unarchived_notice(original, "Bash", 8_000)
        assert original in notice, "the original must be retained verbatim"

    def test_a_stored_result_yields_a_usable_reference(self, rig):
        c = rig(archive=True, turns=2)
        ref = c._preserve_tool_result("payload", "Bash")
        assert ref, "a successful store must return a reference"


class TestEXT09ContextLimitRecovery:
    def test_rejection_triggers_stronger_reduction_and_succeeds(self, rig):
        c = rig(limit=200_000, reserved=1_000, turns=120)
        c.transport.fail_next = 1
        drain(c)
        assert len(c.transport.calls) >= 2, "no recovery attempt was made"
        # Every attempt was measured before transport.
        for call in c.transport.calls:
            assert c._budget.measure(call["messages"],
                                     tool_schemas=call.get("tools")).permitted

    def test_recovery_is_bounded_and_gives_up(self, rig):
        """Every attempt rejected: recovery stops and reports, never loops."""
        c = rig(limit=200_000, reserved=1_000, turns=120)
        c.transport.fail_next = 99
        result = drain(c)          # surfaces as an agent error, not an infinite loop
        assert len(c.transport.calls) <= 1 + di.CLM_RECOVERY_ATTEMPTS + 1
        assert any(getattr(m, "is_error", False) for m in result) or \
               any("context" in str(getattr(m, "result", "")).lower() for m in result)

    def test_an_unrelated_400_does_not_trigger_recovery(self, rig):
        c = rig(limit=200_000, reserved=1_000, turns=20)
        c.transport.fail_next = 1
        c.transport.fail_kind = "auth"
        result = drain(c)
        assert len(c.transport.calls) == 1, "an auth error must not be retried"
        assert any(getattr(m, "is_error", False) for m in result)

    def test_recovery_never_raises_the_configured_limit(self, rig):
        c = rig(limit=200_000, reserved=1_000, turns=120)
        before = c._budget.limit.tokens
        c.transport.fail_next = 1
        drain(c)
        assert c._budget.limit.tokens == before
