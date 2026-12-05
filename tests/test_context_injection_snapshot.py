"""EXT-10: the stateful skill restoration must be consumed exactly once.

A stateful restoration returns its body only on the FIRST call, then nothing —
that is what the real ``SkillSession`` does once it records the skill as
reactivated. A mock that returns the same body forever cannot detect the defect
this suite exists to catch.
"""
from __future__ import annotations

import asyncio
import json

import pytest

import runners.deepinfra as di
from core.context.budget import ContextBudget
from core.context.limits import ContextLimit, LimitSource

SKILL_BODY = "SKILL BODY MARKER: always run the linter before committing."


class _Completion:
    def __init__(self, payload):
        self._payload = payload

    def model_dump(self, exclude_none=True):
        return self._payload


class _Transport:
    def __init__(self):
        self.calls = []
        self.fail_next = 0
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self.fail_next > 0:
            self.fail_next -= 1
            raise RuntimeError(
                "Error code: 400 - maximum context length is 50000 tokens"
            )
        return _Completion({"choices": [{"message": {"role": "assistant",
                                                     "content": "ok"}}]})

    async def close(self):
        pass


class StatefulRestoration:
    """Returns the body once, then nothing. Mirrors the real SkillSession."""

    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.calls > 1:
            return []
        return [{"role": "user", "content": SKILL_BODY}]


@pytest.fixture
def rig(monkeypatch, tmp_path):
    transport = _Transport()

    class _C:
        chat = property(lambda self: transport)

        async def close(self):
            pass

    monkeypatch.setattr(di, "AsyncOpenAI", lambda *a, **kw: _C())

    def build(*, limit=200_000, turns=120, reserved=1_000):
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
        c.messages = [{"role": "system", "content": "S"}]
        for i in range(turns):
            c.messages += [
                {"role": "user", "content": f"step {i}"},
                {"role": "assistant", "content": None,
                 "tool_calls": [{"id": f"c{i}", "type": "function",
                                 "function": {"name": "Bash",
                                              "arguments": json.dumps({"command": "echo " + "x" * 300})}}]},
                {"role": "tool", "tool_call_id": f"c{i}", "content": "o" * 300},
            ]
        restoration = StatefulRestoration()
        c._skill_reactivation_messages = restoration
        c.restoration = restoration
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


class TestSnapshotIsTakenOnce:
    def test_stateful_restoration_is_queried_exactly_once(self, rig):
        c = rig()
        drain(c)
        assert c.restoration.calls == 1, (
            f"injections were consumed {c.restoration.calls} times; the second "
            "call returns nothing and the request loses the skill body"
        )

    def test_the_body_reaches_the_provider(self, rig):
        c = rig()
        drain(c)
        sent = json.dumps(c.transport.calls[0]["messages"])
        assert SKILL_BODY in sent, "skill body absent from the provider request"

    def test_the_body_survives_context_limit_recovery(self, rig):
        c = rig()
        c.transport.fail_next = 1          # first attempt rejected
        drain(c)
        assert len(c.transport.calls) >= 2, "no recovery attempt made"
        for index, call in enumerate(c.transport.calls):
            sent = json.dumps(call["messages"])
            assert SKILL_BODY in sent, (
                f"attempt {index} lost the skill body; recovery re-took the snapshot"
            )

    def test_the_skill_message_keeps_its_user_role(self, rig):
        c = rig()
        drain(c)
        for message in c.transport.calls[0]["messages"]:
            if message.get("content") == SKILL_BODY:
                assert message["role"] == "user"
                break
        else:
            pytest.fail("skill body absent")
