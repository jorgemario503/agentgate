"""EXT-11: no lossy transformation before durable preservation.

Integration-level, as the review requires: a real execution path, a compression
pipeline that demonstrably removes content, a failing artifact store, a unique
sentinel at the END of the handler result, a budget refusal, and a restart.
"""
from __future__ import annotations

import asyncio
import json

import pytest

import runners.deepinfra as di
from core.context.budget import ContextBudget, ContextBudgetExceeded
from core.context.limits import ContextLimit, LimitSource

SENTINEL = "SENTINEL-77b1-TAIL-OF-ORIGINAL"


class _Completion:
    def __init__(self, payload):
        self._payload = payload

    def model_dump(self, exclude_none=True):
        return self._payload


class _Transport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self.responses:
            return _Completion(self.responses.pop(0))
        return _Completion({"choices": [{"message": {"role": "assistant",
                                                     "content": "done"}}]})

    async def close(self):
        pass


class DestructivePipeline:
    """A compression stage that provably removes the sentinel."""

    def process(self, text, tool_name=""):
        return text[:100] + "\n...[compressed hard]"


class FailingStore:
    def put(self, *a, **kw):
        raise OSError("quota exhausted")


class _Store:
    base = "/tmp"

    def get_session_meta(self, thread_id):
        return None

    def append_audit_log(self, *a, **kw):
        return None


@pytest.fixture
def rig(monkeypatch, tmp_path):
    provider = _Transport([])

    class _C:
        chat = property(lambda self: provider)

        async def close(self):
            pass

    monkeypatch.setattr(di, "AsyncOpenAI", lambda *a, **kw: _C())
    monkeypatch.setattr(di, "SUMMARY_MODEL_ID", "", raising=False)

    def build(*, limit=200_000, root=None):
        provider.calls.clear()
        provider.responses = [{"choices": [{"message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "c1", "type": "function",
                            "function": {"name": "Big", "arguments": "{}"}}],
        }}]}]
        c = di.DeepInfraAgentClient(
            model="test-model", api_key="k", tools={}, system_prompt="S",
            session_id="s1", context_window=limit,
            session_store=di.JsonFileSessionStore(directory=str(tmp_path / "h")),
            max_tool_iterations=1,
        )
        c._budget = ContextBudget(
            limit=ContextLimit("test-model", limit, LimitSource.CATALOG),
            reserved_output=1_000,
        )
        c._workspace_id = "ws"
        c._tool_pipeline = DestructivePipeline()
        c._artifact_store = FailingStore() if root is None else root

        from core.tools.registry import Tool, _tool_schema
        big = "A" * 150_000 + SENTINEL
        c.tools = {"Big": Tool(schema=_tool_schema("Big", "big", {}, []),
                               handler=lambda a: big)}
        c.messages = [{"role": "system", "content": "S"}]
        c.transport = provider
        return c

    return build


def drain(c):
    async def _run():
        return [m async for m in c.receive_response()]
    return asyncio.run(_run())


def archived_tool_message(c):
    for m in c.messages:
        if m.get("role") == "tool":
            return m
    raise AssertionError("no tool message in history")


class TestNoLossyTransformBeforePreservation:
    def test_the_sentinel_survives_compression_when_archival_failed(self, rig):
        c = rig()
        drain(c)
        content = archived_tool_message(c)["content"]
        assert SENTINEL in content, (
            "compression ran before the archival check; the only original was "
            "replaced by a compressed copy"
        )
        assert "compressed hard" not in content

    def test_the_original_is_in_history_even_when_the_turn_is_refused(self, rig):
        """Storage failed and the result is too large: refuse, but keep it."""
        c = rig(limit=4_000)
        result = drain(c)
        content = archived_tool_message(c)["content"]
        assert SENTINEL in content, "the original was not retained on refusal"
        assert any(getattr(m, "is_error", False) for m in result)

    def test_the_banner_says_why_it_was_retained(self, rig):
        c = rig()
        drain(c)
        content = archived_tool_message(c)["content"]
        assert "archival storage was unavailable" in content

    def test_a_working_store_still_allows_compression(self, rig, tmp_path):
        from core.context.artifacts import ArtifactStore

        store = ArtifactStore(tmp_path / "art")
        c = rig(root=store)
        drain(c)
        content = archived_tool_message(c)["content"]
        # With preservation established, reduction is allowed and the sentinel
        # lives in the artifact instead of inline.
        assert "compressed hard" in content or SENTINEL not in content
        hits = [p for p in (tmp_path / "art").rglob("*")
                if p.is_file() and SENTINEL.encode() in p.read_bytes()]
        assert hits, "the original must be retrievable from the archive after a restart"


class TestRestart:
    def test_the_retained_original_survives_a_session_restart(self, rig):
        c = rig()
        drain(c)
        retained = archived_tool_message(c)["content"]

        # Restart: persist and reload the history.
        c.session_store.save("s1", c.messages)
        reloaded = c.session_store.load("s1")
        tool_msgs = [m for m in reloaded if m.get("role") == "tool"]
        assert tool_msgs and SENTINEL in tool_msgs[0]["content"]
        assert retained == tool_msgs[0]["content"]
