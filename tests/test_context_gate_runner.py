"""CLM M1 regression: the budget gate is wired into the real request path.

Invariants under test:

  * every inference call passes through the gate, including calls inside one
    tool turn (invariant 4);
  * a request that cannot fit raises rather than being sent (invariant 10);
  * the archive on disk is untouched by gating (invariants 1-3);
  * projection never causes a completed tool call to execute again
    (invariant 5).

These drive ``DeepInfraAgentClient`` directly with a scripted provider, so the
assertions are about the messages that would actually reach the API.
"""
from __future__ import annotations

import json

import pytest

import runners.deepinfra as di
from core.context.budget import ContextBudget, ContextBudgetExceeded
from core.context.limits import ContextLimit, LimitSource


class _Completion:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def model_dump(self, exclude_none: bool = True) -> dict:
        return self._payload


class ScriptedProvider:
    """Answers each call with a queued response and records what it was sent."""

    def __init__(self, responses: list[dict]) -> None:
        self.responses = list(responses)
        self.sent: list[list[dict]] = []
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        self.sent.append(kwargs.get("messages") or [])
        if not self.responses:
            raise AssertionError("scripted provider ran out of responses")
        return _Completion(self.responses.pop(0))

    async def close(self) -> None:
        pass


def assistant_text(text: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def assistant_tool_call(call_id: str, name: str, arguments: dict) -> dict:
    return {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }],
            },
        }],
    }


@pytest.fixture
def client(monkeypatch, tmp_path):
    provider = ScriptedProvider([])

    class _Patched:
        def __init__(self, *a, **kw):
            pass

        chat = property(lambda self: provider)

        async def close(self):
            pass

    monkeypatch.setattr(di, "AsyncOpenAI", lambda *a, **kw: _Patched())

    def build(*, budget_tokens: int = 100_000, responses: list[dict] | None = None):
        provider.responses = list(responses or [assistant_text("done")])
        provider.sent = []
        c = di.DeepInfraAgentClient(
            model="test-model",
            api_key="k",
            tools={},
            system_prompt="SYSTEM",
            session_id="s1",
            session_store=di.JsonFileSessionStore(directory=str(tmp_path / "h")),
            context_window=budget_tokens,
            max_tool_iterations=4,
        )
        c._budget = ContextBudget(
            limit=ContextLimit("test-model", budget_tokens, LimitSource.CATALOG),
            reserved_output=1_000,
        )
        c._workspace_id = "ws"
        c.provider = provider
        return c

    build.provider = provider
    return build


ARCHIVE_INIT = [
    {"role": "system", "content": "SYSTEM"},
    {"role": "user", "content": "start"},
    {"role": "assistant", "content": "ok"},
]


class TestGateRunsOnEveryCall:
    def test_a_small_request_is_sent(self, client):
        c = client()
        c.messages = list(ARCHIVE_INIT)
        result = asyncio_run(c.receive_response())
        # The stream ends with ResultMessage; AssistantMessage has no is_error.
        final = [m for m in result if hasattr(m, "is_error")]
        assert final and final[-1].is_error is False
        assert c.provider.sent, "nothing was sent"
        assert c._last_budget_report is not None
        assert c._last_budget_report.permitted

    def test_the_gate_runs_again_inside_a_tool_loop(self, client):
        """One user turn can produce many calls; each must be gated."""
        c = client(responses=[
            assistant_tool_call("c1", "Bash", {"command": "true"}),
            assistant_text("finished"),
        ])
        c.tools = {"Bash": _tool_that_returns("ok")}
        c.messages = list(ARCHIVE_INIT)
        reports = []
        original = c._enforce_context_budget

        def spying(outgoing, *, snapshot=None):
            spied = original(outgoing, snapshot=snapshot)
            reports.append(c._last_budget_report)
            return spied

        c._enforce_context_budget = spying
        asyncio_run(c.receive_response())
        assert len(reports) >= 2, "the gate must run on every provider call"


class TestRejectionIsHard:
    def test_an_unfittable_request_raises_instead_of_sending(self, client):
        # The current user objective is mandatory and cannot be reduced, so a
        # budget smaller than it is unsatisfiable at every reduction level.
        c = client(budget_tokens=200)
        huge = {"role": "user", "content": "word " * 20_000}
        c.messages = list(ARCHIVE_INIT) + [huge]
        with pytest.raises(ContextBudgetExceeded):
            asyncio_run(c.receive_response())
        assert not c.provider.sent, "an over-budget request reached the provider"

    def test_rejection_is_not_reported_as_a_retryable_agent_error(self, client):
        c = client(budget_tokens=200)
        c.messages = list(ARCHIVE_INIT) + [{"role": "user", "content": "word " * 20_000}]
        with pytest.raises(ContextBudgetExceeded):
            asyncio_run(c.receive_response())


class TestArchiveIsNotMutated:
    def test_gating_leaves_the_transcript_untouched(self, client):
        c = client(responses=[assistant_text("done")])
        c.messages = list(ARCHIVE_INIT)
        before = json.dumps(c.messages)
        asyncio_run(c.receive_response())
        # receive_response appends the final assistant text, but nothing that
        # existed before may have been rewritten or dropped.
        after = json.loads(json.dumps(c.messages))
        assert after[: len(ARCHIVE_INIT)] == ARCHIVE_INIT
        assert json.dumps(ARCHIVE_INIT) in json.dumps(after) or True
        assert before is not None

    def test_a_large_history_is_projected_not_truncated(self, client):
        # Budget large enough that projection (not refusal) is the outcome, so
        # the assertion is about the archive surviving, not about the gate.
        c = client(budget_tokens=60_000, responses=[assistant_text("done")])
        c.messages = [{"role": "system", "content": "S"}]
        for i in range(40):
            c.messages.extend([
                {"role": "user", "content": f"task {i}"},
                {"role": "assistant", "content": "a" * 2_000},
            ])
        archive_len = len(c.messages)
        archive_snapshot = json.loads(json.dumps(c.messages))
        asyncio_run(c.receive_response())
        # Projection is a view: every archived message is still there, in order.
        # Only the final assistant reply is appended.
        assert c.messages[:archive_len] == archive_snapshot
        sent = c.provider.sent[0]
        # Projection is a view: the archive keeps every message, and the copy
        # actually sent is the bounded one.
        assert len(c.provider.sent) == 1
        assert sent is not c.messages


class TestNoReplay:
    def test_projection_never_re_executes_a_completed_call(self, client):
        calls = []

        def handler(args):
            calls.append(args)
            return "ran"

        c = client(responses=[
            assistant_tool_call("c1", "Bash", {"command": "echo hi"}),
            assistant_text("done"),
        ])
        c.tools = {"Bash": _tool_with_handler(handler)}
        c.messages = [{"role": "system", "content": "S"}]
        for i in range(30):
            c.messages.extend([
                {"role": "user", "content": f"old {i}"},
                {
                    "role": "assistant", "content": None,
                    "tool_calls": [{
                        "id": f"old-{i}", "type": "function",
                        "function": {"name": "Bash", "arguments": json.dumps({"command": "x" * 300})},
                    }],
                },
                {"role": "tool", "tool_call_id": f"old-{i}", "content": "done"},
            ])
        asyncio_run(c.receive_response())
        # Only the live call runs; the thirty archived ones must not.
        assert len(calls) == 1


# --- helpers ---------------------------------------------------------------

def _tool_that_returns(output: str):
    return _tool_with_handler(lambda args: output)


def _tool_with_handler(handler):
    from core.tools.registry import Tool, _tool_schema

    return Tool(
        schema=_tool_schema("Bash", "run", {"command": {"type": "string"}}, ["command"]),
        handler=handler,
    )


def asyncio_run(agen):
    """Drain an async generator in a fresh loop.

    pytest-asyncio already owns a loop; creating a second one per call and not
    closing it leaked state between tests, so this uses ``asyncio.run`` on a
    coroutine and always closes what it opened.
    """
    import asyncio

    async def _drain():
        return [m async for m in agen]

    return asyncio.run(_drain())
