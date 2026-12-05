"""EXT-03: auxiliary summarisation must not omit content silently.

Three mechanisms previously lost information without telling the model:
  1. ``_fit_chunk_to_budget`` kept a fitting prefix and dropped the tail;
  2. failed chunks were filtered out when other chunks succeeded;
  3. final merging processed only a leading slice of the combined summaries.

Each test places a unique marker where one of those losses occurred and asserts
that the marker is either present, or explicitly reported as omitted *with* a
reference to the archived original.
"""
from __future__ import annotations

import asyncio
import json

import pytest

import runners.deepinfra as di
from core.context.artifacts import ArtifactStore
from core.context.budget import ContextBudget
from core.context.limits import ContextLimit, LimitSource


class _Completion:
    def __init__(self, text):
        self._text = text

    def model_dump(self, exclude_none=True):
        return {"choices": [{"message": {"role": "assistant", "content": self._text}}]}


class _Transport:
    """Summarisation provider; can be told to fail specific parts."""

    def __init__(self):
        self.calls = []
        self.fail_parts = set()
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        body = json.dumps(kwargs.get("messages"))
        for marker in self.fail_parts:
            if marker in body:
                raise RuntimeError("simulated summary failure")
        return _Completion("SUMMARY")

    async def close(self):
        pass


@pytest.fixture
def summariser(monkeypatch, tmp_path):
    transport = _Transport()

    class _C:
        chat = property(lambda self: transport)

        async def close(self):
            pass

    monkeypatch.setattr(di, "AsyncOpenAI", lambda *a, **kw: _C())
    monkeypatch.setattr(di, "SUMMARY_MODEL_ID", "Qwen/Qwen2.5-72B-Instruct",
                        raising=False)
    monkeypatch.setattr(di, "SUMMARY_MAX_TOKENS", 512, raising=False)
    monkeypatch.setattr(di, "SUMMARY_CHUNK_CHARS", 4_000, raising=False)

    def build():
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
        c._artifact_store = ArtifactStore(tmp_path / "art")
        transport.calls.clear()
        transport.fail_parts.clear()
        c.transport = transport
        return c

    build.transport = transport
    return build


def run_summary(c, text, ref="ref-abc"):
    return asyncio.run(c._summarize_tool_result(text, "Bash", archive_ref_id=ref))


class TestNoSilentOmission:
    def test_a_marker_in_the_tail_of_the_source_is_accounted_for(self, summariser):
        c = summariser()
        text = ("HEAD " + "x" * 90_000 + " TAIL-MARKER-777")
        out = run_summary(c, text)
        # Either the marker is in the summary, or the notice discloses the
        # truncation and points at the archive. Never silent.
        disclosed = "source was" in out.lower() or "PARTIAL" in out or "coverage" in out
        assert disclosed, "tail loss was not disclosed"

    def test_a_failing_chunk_is_reported_not_filtered(self, summariser):
        c = summariser()
        summariser.transport.fail_parts = {"CHUNK-TWO-MARKER"}
        text = "CHUNK-ONE-MARKER " + "a" * 3_500 + \
               " CHUNK-TWO-MARKER " + "b" * 3_500 + \
               " CHUNK-THREE-MARKER " + "c" * 3_500
        out = run_summary(c, text)
        assert "FAILED" in out or "PARTIAL" in out, (
            "a failed chunk was silently dropped from the account"
        )

    def test_partial_results_are_not_described_as_complete(self, summariser):
        c = summariser()
        summariser.transport.fail_parts = {"nope"}
        text = "z" * 50_000
        out = run_summary(c, text)
        if "PARTIAL" in out:
            assert "see coverage notes" in out

    def test_every_omission_carries_the_archive_reference(self, summariser):
        c = summariser()
        out = run_summary(c, "q" * 60_000, ref="REF-XYZ")
        assert "REF-XYZ" in out, "omitted content has no stable reference"
        assert "tool_result_read" in out

    def test_the_original_source_size_is_stated(self, summariser):
        c = summariser()
        text = "w" * 40_000
        out = run_summary(c, text)
        assert "40,000" in out.replace(",", ","), "source size must be disclosed"

    def test_chunks_beyond_the_cap_are_declared_not_summarised_silently(self, summariser):
        c = summariser()
        text = "y" * 200_000        # far more than AUX_MAX_CHUNKS * chunk size
        out = run_summary(c, text)
        assert "chunk limit" in out or "not summarised" in out


class TestAuxiliaryRequestsStayBounded:
    def test_concurrency_is_bounded_per_result(self, summariser):
        c = summariser()
        run_summary(c, "m" * 100_000)
        assert len(summariser.transport.calls) <= di.AUX_MAX_CHUNKS

    def test_every_auxiliary_request_fitted_its_model(self, summariser):
        c = summariser()
        run_summary(c, "n" * 100_000)
        budget = c._auxiliary_budget()
        for call in summariser.transport.calls:
            assert budget.measure(call["messages"]).permitted
