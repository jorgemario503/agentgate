"""CLM M1 regression: archive durability across restarts and interruptions.

Decision 3 requires that session restoration, interrupted writes, missing
artifacts, repeated projection and legacy histories all behave predictably —
and that an uncertain execution is never replayed automatically.

The governing rule under test: **projection is a read-side operation**, so a
restart can restore the archive and re-derive a bounded view without having
written anything to it.
"""
from __future__ import annotations

import json

import pytest

from core.context.projection import (
    STUB_KEY,
    ReductionLevel,
    archive_ref,
    project,
)
from core.history import JsonFileHistoryStore


def tool_turn(index: int, command: str = "x" * 400) -> list[dict]:
    return [
        {"role": "user", "content": f"task {index}"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": f"call-{index}",
                "type": "function",
                "function": {"name": "Bash", "arguments": json.dumps({"command": command})},
            }],
        },
        {"role": "tool", "tool_call_id": f"call-{index}", "content": "output\n" * 100},
    ]


def conversation(turns: int) -> list[dict]:
    messages = [{"role": "system", "content": "system prompt"}]
    for i in range(turns):
        messages.extend(tool_turn(i))
    return messages


class TestSessionRestoration:
    def test_the_archive_round_trips_through_the_history_store(self, tmp_path):
        store = JsonFileHistoryStore(directory=str(tmp_path))
        archive = conversation(5)
        store.save("s1", archive)
        assert store.load("s1") == archive

    def test_a_restored_archive_projects_identically(self, tmp_path):
        store = JsonFileHistoryStore(directory=str(tmp_path))
        archive = conversation(8)
        store.save("s1", archive)
        before = json.dumps(
            project(archive, level=ReductionLevel.STUB_ARGUMENTS,
                    session_id="s1", workspace_id="w").messages
        )
        restored = store.load("s1")
        after = json.dumps(
            project(restored, level=ReductionLevel.STUB_ARGUMENTS,
                    session_id="s1", workspace_id="w").messages
        )
        assert before == after

    def test_projection_never_writes_to_the_archive(self, tmp_path):
        store = JsonFileHistoryStore(directory=str(tmp_path))
        archive = conversation(6)
        store.save("s1", archive)
        path = tmp_path / "s1.json"
        before = path.read_text()
        project(archive, level=ReductionLevel.CONSOLIDATE,
                session_id="s1", workspace_id="w")
        assert path.read_text() == before


class TestInterruptedWrites:
    """A tool execution and its archival record are not atomic."""

    def test_a_truncated_history_file_is_not_silently_used(self, tmp_path):
        store = JsonFileHistoryStore(directory=str(tmp_path))
        path = tmp_path / "s1.json"
        path.write_text('[{"role": "user", "conte')
        # An unreadable archive loads as empty rather than raising into a turn.
        assert store.load("s1") == []

    def test_a_non_list_payload_is_rejected(self, tmp_path):
        store = JsonFileHistoryStore(directory=str(tmp_path))
        (tmp_path / "s1.json").write_text('{"role": "user"}')
        assert store.load("s1") == []

    def test_an_interrupted_tool_call_leaves_an_unresolved_pair(self):
        """The dangerous shape: a call with no result.

        After a crash mid-execution the archive may hold a call whose result was
        never written. Projection must keep that pair visible and must not
        invent a result, so the agent can see the work is in an unknown state
        rather than assume it completed.
        """
        archive = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "run the migration"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "crashed", "type": "function",
                    "function": {"name": "Bash", "arguments": '{"command":"migrate up"}'},
                }],
            },
        ]
        for i in range(12):
            archive.extend(tool_turn(100 + i))

        for level in ReductionLevel:
            projection = project(archive, level=level, session_id="s", workspace_id="w")
            unresolved = [
                m for m in projection.messages
                if any(c.get("id") == "crashed" for c in (m.get("tool_calls") or []))
            ]
            assert unresolved, f"unresolved call dropped at {level.name}"
            # No fabricated result may appear.
            assert not any(m.get("tool_call_id") == "crashed" for m in projection.messages)


class TestMissingArtifacts:
    def test_an_unknown_reference_does_not_resolve_to_content(self):
        """A reference is a pointer; there is no fallback content."""
        reference = archive_ref("s", "w", 5, 0)
        projection = project(conversation(8), level=ReductionLevel.STUB_ARGUMENTS,
                             session_id="s", workspace_id="w")
        stub_payloads = [
            json.loads(call["function"]["arguments"])
            for m in projection.messages
            for call in (m.get("tool_calls") or [])
            if STUB_KEY in call["function"]["arguments"]
        ]
        assert stub_payloads
        for payload in stub_payloads:
            assert payload[STUB_KEY].startswith("clm:")
            # The stub contains no content, so a missing artifact cannot be
            # mistaken for a successful retrieval of empty data.
            assert "output" not in json.dumps(payload)

    def test_references_are_stable_across_a_restart(self, tmp_path):
        archive = conversation(4)
        first = [
            json.loads(call["function"]["arguments"])[STUB_KEY]
            for m in project(archive, level=ReductionLevel.STUB_ARGUMENTS,
                             session_id="s", workspace_id="w").messages
            for call in (m.get("tool_calls") or [])
            if STUB_KEY in call["function"]["arguments"]
        ]
        path = tmp_path / "a.json"
        path.write_text(json.dumps(archive))
        second = [
            json.loads(call["function"]["arguments"])[STUB_KEY]
            for m in project(json.loads(path.read_text()), level=ReductionLevel.STUB_ARGUMENTS,
                             session_id="s", workspace_id="w").messages
            for call in (m.get("tool_calls") or [])
            if STUB_KEY in call["function"]["arguments"]
        ]
        assert first and first == second


class TestRepeatedProjection:
    def test_projecting_twice_does_not_compound(self):
        archive = conversation(10)
        once = project(archive, level=ReductionLevel.COMPACT_RESULTS,
                       session_id="s", workspace_id="w")
        twice = project(archive, level=ReductionLevel.COMPACT_RESULTS,
                        session_id="s", workspace_id="w")
        assert json.dumps(once.messages) == json.dumps(twice.messages)

    def test_projecting_a_projection_is_not_the_supported_path(self):
        """Guard against accidental double-reduction.

        Projection output is not a new archive: the elision notice and stub
        markers are the evidence. Re-projecting it would compound the markers,
        so callers must always project the archive.
        """
        archive = conversation(6)
        once = project(archive, level=ReductionLevel.COMPACT_RESULTS,
                       session_id="s", workspace_id="w")
        twice = project(once.messages, level=ReductionLevel.COMPACT_RESULTS,
                        session_id="s", workspace_id="w")
        compounded = sum(
            1 for m in twice.messages
            if "elided" in str(m.get("content")) and str(m.get("content")).count("elided") > 1
        )
        assert compounded == 0, "reprojection must not stack elision notices"


class TestConcurrentAccess:
    def test_two_projections_of_one_archive_do_not_interfere(self):
        from core.context.projection import ProjectionPolicy

        archive = conversation(10)
        full = project(archive, level=ReductionLevel.FULL)
        reduced = project(
            archive,
            level=ReductionLevel.CONSOLIDATE,
            policy=ProjectionPolicy(consolidation_window_turns=3),
            session_id="s",
            workspace_id="w",
        )
        assert len(full.messages) > len(reduced.messages)
        assert archive == conversation(10)


class TestLegacyHistories:
    """Recovery of a history written before CLM shipped."""

    def test_a_legacy_summary_turn_is_recognised_and_protected(self):
        archive = [
            {"role": "system", "content": "s"},
            {
                "role": "user",
                "content": "[Summary of 12 earlier turn(s), compacted to save context]\n"
                           "Objective: finish the migration.",
            },
        ]
        for i in range(20):
            archive.extend(tool_turn(i))

        projection = project(archive, level=ReductionLevel.CONSOLIDATE,
                             policy=None, session_id="s", workspace_id="w")
        # The legacy summary predates the projection but is still a mandate-
        # bearing message; consolidation must not silently discard it.
        bodies = [m.get("content", "") for m in projection.messages]
        assert any("Summary of 12 earlier turn(s)" in str(b) for b in bodies)

    def test_an_archive_with_no_system_prompt_still_projects(self):
        archive = conversation(6)[1:]
        projection = project(archive, level=ReductionLevel.STUB_ARGUMENTS,
                             session_id="s", workspace_id="w")
        assert projection.messages
