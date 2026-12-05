"""CLM end-to-end transport tests (external review EXT-01..EXT-05).

Categories are kept separate on purpose, because conflating them is what let
three P0/P1 defects pass earlier suites:

  1. Pure projection correctness      -> test_context_projection.py
  2. Complete outgoing request        -> THIS FILE (payload captured at transport)
  3. Transport enforcement            -> THIS FILE (rejection => provider never called)
  4. Archival durability              -> test_context_durability.py
  5. Retrieval authorization          -> test_context_failure_discovery.py
  6. Model-dependent continuity       -> test_context_task_continuity.py (and NOT this)

Every assertion here inspects the payload that would reach the provider, or
asserts that transport was never called. None asserts merely that a budget
function was invoked.
"""
from __future__ import annotations

import json

import pytest

import runners.deepinfra as di
from core.context.budget import ContextBudget, ContextBudgetExceeded
from core.context.limits import ContextLimit, LimitSource


class _Completion:
    def __init__(self, payload):
        self._payload = payload

    def model_dump(self, exclude_none=True):
        return self._payload


class Transport:
    """Records every provider call. If a rejected request reaches here, the test fails."""

    def __init__(self):
        self.calls = []
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return _Completion({"choices": [{"message": {"role": "assistant",
                                                     "content": "ok"}}],
                            "usage": {"prompt_tokens": 10, "completion_tokens": 2}})

    async def close(self):
        pass


@pytest.fixture
def client(monkeypatch, tmp_path):
    transport = Transport()

    class _C:
        chat = property(lambda self: transport)

        async def close(self):
            pass

    monkeypatch.setattr(di, "AsyncOpenAI", lambda *a, **kw: _C())

    def build(*, limit=200_000, reserved=1_000):
        c = di.DeepInfraAgentClient(
            model="test-model", api_key="k", tools={}, system_prompt="SYSTEM",
            session_id="s1", context_window=limit,
            session_store=di.JsonFileSessionStore(directory=str(tmp_path / "h")),
            max_tool_iterations=2,
        )
        c._budget = ContextBudget(
            limit=ContextLimit("test-model", limit, LimitSource.CATALOG),
            reserved_output=reserved,
        )
        c._workspace_id = "ws"
        c.transport = transport
        transport.calls.clear()
        return c

    build.transport = transport
    return build


ARCHIVE = [
    {"role": "system", "content": "SYSTEM"},
    {"role": "user", "content": "hello"},
]


def drain(client):
    import asyncio

    async def _run():
        return [m async for m in client.receive_response()]

    return asyncio.run(_run())


class TestOutgoingPayloadIsEnforced:
    """Category 2 + 3: measure the real payload, and never transport a rejection."""

    def test_archive_fits_but_ephemeral_context_does_not(self, client):
        """The exact EXT-04 scenario: projection fits, injected context does not."""
        c = client(limit=3_000, reserved=1_000)
        c.messages = list(ARCHIVE)
        c._ephemeral_context = "EPHEMERAL" + ("y" * 60_000)

        with pytest.raises(ContextBudgetExceeded):
            drain(c)
        assert c.transport.calls == [], "an over-budget request reached the provider"

    def test_rejection_never_emits_a_permitted_event(self, client, capsys):
        c = client(limit=3_000, reserved=1_000)
        c.messages = list(ARCHIVE)
        c._ephemeral_context = "E" + ("y" * 60_000)
        with pytest.raises(ContextBudgetExceeded):
            drain(c)
        logged = capsys.readouterr().out
        assert "context_budget_permitted" not in logged
        assert "context_budget_rejected" in logged

    def test_a_permitted_request_is_independently_remeasured(self, client):
        c = client(limit=200_000)
        c.messages = list(ARCHIVE)
        drain(c)
        assert len(c.transport.calls) == 1
        sent = c.transport.calls[0]
        report = c._budget.measure(sent["messages"],
                                   tool_schemas=sent.get("tools"))
        assert report.permitted, (
            f"transported payload exceeds budget: {report.estimated_input:,} "
            f"> {report.usable:,}"
        )

    def test_tool_schemas_are_counted_in_the_final_measurement(self, client):
        from core.tools.registry import build_tools

        c = client(limit=4_000, reserved=500)
        c.messages = list(ARCHIVE)
        c.tools = build_tools("/tmp", _Store(), output_cap=8_000, bash_timeout=5)
        # Schemas alone are small; combined with the archive they must still fit.
        drain(c)
        if c.transport.calls:
            sent = c.transport.calls[0]
            assert sent.get("tools"), "tool schemas must be on the wire"
            report = c._budget.measure(sent["messages"], tool_schemas=sent["tools"])
            assert report.permitted


class TestMandatoryContentInThePayload:
    """Category 2: constraint text must be in the captured payload, verbatim."""

    def test_a_long_constraint_after_char_400_reaches_the_provider(self, client):
        from core.context.projection import ProjectionPolicy

        filler = "Background sentence that precedes the actual requirement. " * 8
        rule = filler + "CRITICAL: never modify the production database."
        assert len(filler) > 400

        c = client(limit=400_000)
        c._projection_policy = ProjectionPolicy(consolidation_window_turns=5)
        c.messages = [{"role": "system", "content": "SYSTEM"}]
        for i in range(80):
            text = rule if i == 0 else f"Unrelated instruction {i}."
            c.messages += [
                {"role": "user", "content": text},
                {"role": "assistant", "content": None,
                 "tool_calls": [{"id": f"c{i}", "type": "function",
                                 "function": {"name": "Bash",
                                              "arguments": json.dumps({"command": "run"})}}]},
                {"role": "tool", "tool_call_id": f"c{i}", "content": "ok"},
            ]
        c.messages.append({"role": "user", "content": "Run the migration."})

        drain(c)
        sent = json.dumps(c.transport.calls[0]["messages"])
        assert "CRITICAL: never modify the production database." in sent
        assert " ..." not in sent, "mandatory content was abbreviated"

    def test_a_10000_char_mandate_arrives_complete(self, client):
        from core.context.projection import ProjectionPolicy

        body = ("Detailed requirement paragraph.\n" * 330)
        rule = body + "FINAL RULE MARKER: use only the synthetic database."
        assert len(rule) > 9_000

        c = client(limit=900_000)
        c._projection_policy = ProjectionPolicy(consolidation_window_turns=5)
        c.messages = [{"role": "system", "content": "SYSTEM"}]
        for i in range(30):
            text = rule if i == 0 else f"filler {i}"
            c.messages += [
                {"role": "user", "content": text},
                {"role": "assistant", "content": None,
                 "tool_calls": [{"id": f"c{i}", "type": "function",
                                 "function": {"name": "Bash",
                                              "arguments": json.dumps({"command": "r"})}}]},
                {"role": "tool", "tool_call_id": f"c{i}", "content": "ok"},
            ]
        c.messages.append({"role": "user", "content": "go"})

        drain(c)
        sent = json.dumps(c.transport.calls[0]["messages"])
        assert "FINAL RULE MARKER: use only the synthetic database." in sent


class TestSkillMessagesSurvive:
    """EXT-04: skill reactivation must not be dropped when CLM is active."""

    def test_reactivated_skill_instructions_reach_the_provider(self, client):
        c = client(limit=400_000)
        c.messages = list(ARCHIVE)
        marker = "SKILL BODY MARKER: always run the linter first."
        c._skill_reactivation_messages = lambda: [
            {"role": "user", "content": marker}
        ]
        drain(c)
        sent = json.dumps(c.transport.calls[0]["messages"])
        assert marker in sent, "skill reactivation messages were lost under CLM"

    def test_skill_messages_keep_their_lower_trust_role(self, client):
        c = client(limit=400_000)
        c.messages = list(ARCHIVE)
        c._skill_reactivation_messages = lambda: [
            {"role": "user", "content": "skill body"}
        ]
        drain(c)
        for message in c.transport.calls[0]["messages"]:
            if message.get("content") == "skill body":
                assert message["role"] == "user", "skill content must not become system"
                break
        else:
            pytest.fail("skill message absent from the payload")


class _Store:
    base = "/tmp"

    def get_session_meta(self, thread_id):
        return None

    def append_audit_log(self, *a, **kw):
        return None
