"""EXT-02: raw tool output must be archived before any lossy transformation.

The claim "full output is preserved in the execution archive" was previously
only true when the optional compression feature happened to be enabled, because
that is the only path that wrote to the ArtifactStore. These tests execute the
real tool-result path and retrieve a sentinel from the archived original.
"""
from __future__ import annotations

import asyncio
import json

import pytest

import runners.deepinfra as di
from core.context.artifacts import ArtifactStore
from core.context.budget import ContextBudget
from core.context.limits import ContextLimit, LimitSource

SENTINEL = "SENTINEL-9f3c2a-TAIL-MARKER-END"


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
        self.calls.append(kwargs)
        if not self.responses:
            return _Completion({"choices": [{"message": {"role": "assistant",
                                                         "content": "done"}}]})
        return _Completion(self.responses.pop(0))

    async def close(self):
        pass


def tool_reply():
    return {"choices": [{"message": {
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "c1", "type": "function",
                        "function": {"name": "Big",
                                     "arguments": json.dumps({})}}],
    }}]}


@pytest.fixture
def rig(monkeypatch, tmp_path):
    transport = _Transport([tool_reply()])

    class _C:
        chat = property(lambda self: transport)

        async def close(self):
            pass

    monkeypatch.setattr(di, "AsyncOpenAI", lambda *a, **kw: _C())
    monkeypatch.setattr(di, "SUMMARY_MODEL_ID", "", raising=False)

    def build(*, compression: bool, store_root):
        c = di.DeepInfraAgentClient(
            model="test-model", api_key="k", tools={}, system_prompt="S",
            session_id="s1", context_window=100_000,
            session_store=di.JsonFileSessionStore(directory=str(tmp_path / "h")),
            max_tool_iterations=1,
        )
        c._budget = ContextBudget(
            limit=ContextLimit("test-model", 100_000, LimitSource.CATALOG),
            reserved_output=1_000,
        )
        c._workspace_id = "ws"
        # The archival store is independent of the optional compression flag.
        c._artifact_store = ArtifactStore(store_root)
        # Compression pipeline is None when the feature is off.
        c._tool_pipeline = _Pipeline() if compression else None
        c.transport = transport

        from core.tools.registry import Tool, _tool_schema
        big = "A" * 200_000 + SENTINEL
        c.tools = {"Big": Tool(
            schema=_tool_schema("Big", "returns a lot", {}, []),
            handler=lambda args: big,
        )}
        transport.calls.clear()
        transport.responses = [tool_reply()]
        return c

    return build


class _Pipeline:
    """Stands in for the optional compression stage; truncates aggressively."""

    def process(self, text, tool_name=""):
        return text[:2000] + "\n...[compressed]"


def run(c):
    async def _drain():
        return [m async for m in c.receive_response()]
    return asyncio.run(_drain())


def _tool_message(c):
    for m in c.messages:
        if m.get("role") == "tool":
            return m
    raise AssertionError("no tool message archived")


class TestOriginalIsArchived:
    @pytest.mark.parametrize("compression", [True, False])
    def test_the_sentinel_survives_in_the_store(self, rig, tmp_path, compression):
        c = rig(compression=compression, store_root=tmp_path / f"art-{compression}")
        run(c)
        message = _tool_message(c)
        # The model-facing text is reduced...
        assert len(message["content"]) < 200_000
        # ...but the raw result was archived regardless of the compression flag.
        stored = (tmp_path / f"art-{compression}")
        found = list(stored.rglob("*"))
        assert any(p.is_file() for p in found), f"nothing archived with compression={compression}"

        store = ArtifactStore(stored)
        # Discover by scanning the scope: the reference is minted from content.
        payload = SENTINEL.encode()
        hits = [p for p in stored.rglob("*") if p.is_file() and payload in p.read_bytes()]
        assert hits, f"sentinel absent from the archive with compression={compression}"

    def test_summarisation_failure_still_leaves_the_original(self, rig, tmp_path):
        # A summary model is configured but every call fails.
        c = rig(compression=False, store_root=tmp_path / "art-fail")
        c._summary_model_id = "broken"
        run(c)
        stored = tmp_path / "art-fail"
        hits = [p for p in stored.rglob("*")
                if p.is_file() and SENTINEL.encode() in p.read_bytes()]
        assert hits, "the original was lost when summarisation failed"

    def test_the_notice_reports_the_artifact_reference(self, rig, tmp_path):
        c = rig(compression=False, store_root=tmp_path / "art-ref")
        run(c)
        content = _tool_message(c)["content"]
        assert "tool_result_read" in content, (
            "reduced text must tell the model how to retrieve the original"
        )

    def test_the_sentinel_is_retrievable_after_a_restart(self, rig, tmp_path):
        root = tmp_path / "art-restart"
        c = rig(compression=False, store_root=root)
        run(c)

        # "Restart": a fresh store object over the same directory.
        store = ArtifactStore(root)
        path = next(p for p in root.rglob("*")
                    if p.is_file() and SENTINEL.encode() in p.read_bytes())
        assert SENTINEL in path.read_text(errors="replace")
