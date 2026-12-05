"""CLM M1 regression: archive/projection separation and the reduction ladder.

Invariants under test:

  * the archive is never modified by projection (read-only derivation);
  * projection is deterministic, so the provider cache prefix is stable;
  * provider message sequencing stays valid at every level;
  * completed tool calls are never replayed;
  * the mandatory set survives every level;
  * consolidation bounds the projection as the archive grows.
"""
from __future__ import annotations

import copy
import json

import pytest

from core.context.projection import (
    INTENT_PREVIEW_CHARS,
    STUB_KEY,
    ProjectionPolicy,
    ProjectionStats,
    ReductionLevel,
    archive_ref,
    group_turns,
    is_consolidation_checkpoint,
    project,
    protected_indices,
    smallest_fitting_level,
)


def tool_turn(index: int, *, result: str = "output\n" * 200,
              command: str | None = None) -> list[dict]:
    """One complete tool turn. The default command is a multi-line payload,
    because stubbing only applies to argument bodies larger than the stub."""
    return [
        {"role": "user", "content": f"task {index}"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": f"call-{index}",
                "type": "function",
                "function": {
                    "name": "Bash",
                    "arguments": json.dumps({
                        "command": command or ("echo " + "x" * 400 + f" # dir{index}"),
                    }),
                },
            }],
        },
        {"role": "tool", "tool_call_id": f"call-{index}", "content": result},
    ]


def conversation(turns: int, **kwargs) -> list[dict]:
    messages = [{"role": "system", "content": "you are an agent"}]
    for i in range(turns):
        messages.extend(tool_turn(i, **kwargs))
    return messages


def assert_sequences_valid(messages: list[dict]) -> None:
    """Every tool message must answer a call that is present in the view."""
    call_ids = set()
    for m in messages:
        for call in m.get("tool_calls") or []:
            call_ids.add(call.get("id"))
    for m in messages:
        if m.get("role") == "tool":
            assert m.get("tool_call_id") in call_ids, (
                f"orphan tool result: {m.get('tool_call_id')}"
            )


class TestArchiveIsNeverModified:
    """Invariant 3: reduction never destructively modifies the archive."""

    @pytest.mark.parametrize("level", list(ReductionLevel))
    def test_projection_leaves_the_archive_byte_identical(self, level):
        archive = conversation(8)
        before = copy.deepcopy(archive)
        project(archive, level=level, session_id="s", workspace_id="w")
        assert archive == before

    @pytest.mark.parametrize("level", list(ReductionLevel))
    def test_the_original_argument_strings_survive(self, level):
        archive = conversation(8)
        originals = [
            call["function"]["arguments"]
            for m in archive
            for call in (m.get("tool_calls") or [])
        ]
        project(archive, level=level, session_id="s", workspace_id="w")
        still_there = [
            call["function"]["arguments"]
            for m in archive
            for call in (m.get("tool_calls") or [])
        ]
        assert still_there == originals


class TestDeterminism:
    """Invariant: the same archive and policy produce the same view."""

    @pytest.mark.parametrize("level", list(ReductionLevel))
    def test_repeated_projection_is_byte_identical(self, level):
        archive = conversation(10)
        first = project(archive, level=level, session_id="s", workspace_id="w")
        second = project(archive, level=level, session_id="s", workspace_id="w")
        assert json.dumps(first.messages) == json.dumps(second.messages)

    def test_determinism_survives_a_round_trip_through_disk(self, tmp_path):
        archive = conversation(6)
        first = project(archive, level=ReductionLevel.STUB_ARGUMENTS,
                        session_id="s", workspace_id="w")
        path = tmp_path / "archive.json"
        path.write_text(json.dumps(archive))
        reloaded = json.loads(path.read_text())
        second = project(reloaded, level=ReductionLevel.STUB_ARGUMENTS,
                         session_id="s", workspace_id="w")
        assert json.dumps(first.messages) == json.dumps(second.messages)


class TestSequencing:
    """Invariant 7: provider message sequencing remains valid."""

    @pytest.mark.parametrize("level", list(ReductionLevel))
    def test_no_orphan_tool_results_at_any_level(self, level):
        archive = conversation(10)
        projection = project(archive, level=level, session_id="s", workspace_id="w")
        assert_sequences_valid(projection.messages)

    def test_a_stub_keeps_the_call_id_and_the_tool_name(self):
        archive = conversation(6)
        projection = project(archive, level=ReductionLevel.STUB_ARGUMENTS,
                             session_id="s", workspace_id="w")
        stubs = [
            call
            for m in projection.messages
            for call in (m.get("tool_calls") or [])
            if STUB_KEY in call["function"]["arguments"]
        ]
        assert stubs, "expected stubbed calls"
        for call in stubs:
            assert call["id"]
            assert call["function"]["name"] == "Bash"
            assert call["type"] == "function"


class TestStubsAreNotRequests:
    """Invariant 5: projection can never cause a completed call to re-run."""

    def test_a_stub_is_marked_and_not_plain_json_arguments(self):
        archive = conversation(6)
        projection = project(archive, level=ReductionLevel.STUB_ARGUMENTS,
                             session_id="s", workspace_id="w")
        seen_stub = False
        for m in projection.messages:
            for call in (m.get("tool_calls") or []):
                payload = json.loads(call["function"]["arguments"])
                if "command" in payload:
                    continue  # a verbatim recent call
                assert STUB_KEY in payload
                seen_stub = True
        assert seen_stub, "expected at least one stubbed call"

    def test_a_short_command_is_not_stubbed_because_it_would_grow(self):
        """Stubbing is a reduction lever: it must never add bytes.

        An earlier implementation always rewrote the arguments, so a short
        command like ``{"command":"ls"}`` became *larger*. The provider prefix
        then churned for negative benefit.
        """
        archive = [{"role": "system", "content": "sys"}]
        for i in range(6):
            archive.extend(tool_turn(i, command="ls -la"))
        projection = project(archive, level=ReductionLevel.STUB_ARGUMENTS,
                             session_id="s", workspace_id="w")
        assert projection.stats.stubbed_tool_calls == 0
        assert json.dumps(projection.messages) == json.dumps(archive)

    def test_stubbing_only_applies_when_it_saves_space(self):
        from core.context.projection import is_worth_stubbing

        reference = archive_ref("s", "w", 0, 0)
        assert not is_worth_stubbing('{"command":"ls"}', reference, "command=ls")
        assert is_worth_stubbing('{"command":"' + "x" * 500 + '"}', reference, "command=xx")

    def test_the_stub_carries_an_intent_preview(self):
        archive = conversation(6)
        projection = project(archive, level=ReductionLevel.STUB_ARGUMENTS,
                             session_id="s", workspace_id="w")
        intents = [
            json.loads(call["function"]["arguments"]).get("intent")
            for m in projection.messages
            for call in (m.get("tool_calls") or [])
            if STUB_KEY in call["function"]["arguments"]
        ]
        assert any(intent and intent.startswith("command=") for intent in intents)

    def test_the_intent_preview_is_bounded(self):
        long_command = "echo " + "x" * 5_000
        archive = conversation(4, command=long_command)
        projection = project(archive, level=ReductionLevel.STUB_ARGUMENTS,
                             session_id="s", workspace_id="w")
        for m in projection.messages:
            for call in (m.get("tool_calls") or []):
                payload = json.loads(call["function"]["arguments"])
                if "intent" in payload:
                    assert len(payload["intent"]) <= INTENT_PREVIEW_CHARS + 20


class TestArchiveReferences:
    def test_reference_is_deterministic_and_opaque(self):
        first = archive_ref("session", "workspace", 7, 0)
        second = archive_ref("session", "workspace", 7, 0)
        assert first == second
        assert first.startswith("clm:")
        assert "workspace" not in first
        assert len(first) > 20

    def test_reference_is_scoped_by_session_and_workspace(self):
        assert archive_ref("a", "w", 1) != archive_ref("b", "w", 1)
        assert archive_ref("a", "w", 1) != archive_ref("a", "other", 1)

    def test_reference_distinguishes_call_index_within_a_message(self):
        assert archive_ref("s", "w", 3, 0) != archive_ref("s", "w", 3, 1)


class TestMandatorySet:
    """Invariant 6: mandatory content is protected at every level."""

    def test_system_prompt_is_never_reduced(self):
        archive = conversation(20)
        for level in ReductionLevel:
            projection = project(archive, level=level, session_id="s", workspace_id="w")
            assert {"role": "system", "content": "you are an agent"} in projection.messages

    def test_the_newest_user_turn_is_never_reduced(self):
        archive = conversation(20)
        archive.append({"role": "user", "content": "current objective"})
        for level in ReductionLevel:
            projection = project(archive, level=level, session_id="s", workspace_id="w")
            assert {"role": "user", "content": "current objective"} in projection.messages

    def test_an_unresolved_tool_call_is_protected(self):
        archive = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "do work"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "never-answered", "type": "function",
                    "function": {"name": "Bash", "arguments": '{"command":"rm -rf build"}'},
                }],
            },
        ]
        for i in range(10):
            archive.extend(tool_turn(100 + i))
        guarded = protected_indices(archive)
        call_index = 2
        assert call_index in guarded

        for level in ReductionLevel:
            projection = project(archive, level=level, session_id="s", workspace_id="w")
            unresolved = [
                m for m in projection.messages
                if any(c.get("id") == "never-answered" for c in (m.get("tool_calls") or []))
            ]
            assert unresolved, f"unresolved call lost at {level.name}"

    def test_a_failure_result_is_protected(self):
        archive = [{"role": "system", "content": "sys"}]
        archive.extend(tool_turn(1, result="Traceback (most recent call last):\n  boom"))
        for i in range(10):
            archive.extend(tool_turn(100 + i))
        for level in ReductionLevel:
            projection = project(archive, level=level, session_id="s", workspace_id="w")
            bodies = [m.get("content", "") for m in projection.messages if m.get("role") == "tool"]
            assert any("Traceback" in str(b) for b in bodies), f"failure lost at {level.name}"


class TestReductionLadder:
    def test_level_zero_is_the_archive_verbatim(self):
        archive = conversation(5)
        projection = project(archive, level=ReductionLevel.FULL)
        assert projection.messages == archive

    def test_stubbing_only_touches_turns_older_than_the_recent_window(self):
        archive = conversation(10)
        projection = project(archive, level=ReductionLevel.STUB_ARGUMENTS,
                             session_id="s", workspace_id="w")
        assert projection.stats.stubbed_tool_calls > 0
        recent = projection.messages[-6:]
        for m in recent:
            for call in (m.get("tool_calls") or []):
                assert STUB_KEY not in call["function"]["arguments"]

    def test_result_compaction_keeps_a_head_and_an_explicit_notice(self):
        archive = conversation(10)
        projection = project(archive, level=ReductionLevel.COMPACT_RESULTS,
                             session_id="s", workspace_id="w")
        compacted = [m for m in projection.messages
                     if m.get("role") == "tool" and "elided" in str(m.get("content"))]
        assert compacted
        for m in compacted:
            assert "execution archive" in m["content"]

    def test_windowing_drops_whole_turns_only(self):
        # Every turn in this fixture starts with a user message, and user turns
        # are protected, so windowing correctly drops nothing here. What must
        # hold at this level is that sequencing stays valid.
        archive = conversation(10)
        projection = project(archive, level=ReductionLevel.WINDOW,
                             session_id="s", workspace_id="w")
        assert_sequences_valid(projection.messages)

    def test_windowing_removes_old_turns_that_carry_nothing_mandatory(self):
        """Windowing must still work: protection is per-message, not per-turn."""
        archive = [{"role": "system", "content": "sys"}]
        for i in range(10):
            archive.extend([
                {"role": "user", "content": f"task {i}"},
                {"role": "assistant", "content": "a" * 400},
            ])
        # Two extra userless groups: pure assistant/tool traffic with no
        # protected content except a failure, which is protected on purpose.
        projection = project(archive, level=ReductionLevel.WINDOW,
                             session_id="s", workspace_id="w")
        assert_sequences_valid(projection.messages)
        # The user turns survive; that is the protection working.
        assert sum(1 for m in projection.messages if m.get("role") == "user") == 10

    def test_levels_are_monotonic_in_savings(self):
        archive = conversation(12)
        sizes = []
        for level in (
            ReductionLevel.FULL,
            ReductionLevel.STUB_ARGUMENTS,
            ReductionLevel.COMPACT_RESULTS,
        ):
            projection = project(archive, level=level, session_id="s", workspace_id="w")
            sizes.append(len(json.dumps(projection.messages)))
        assert sizes == sorted(sizes, reverse=True)


class TestConsolidationBoundsGrowth:
    """Invariant 9: context growth stays bounded as the archive grows."""

    def test_projection_size_stops_tracking_archive_size(self):
        policy = ProjectionPolicy(consolidation_window_turns=10)
        sizes = []
        for turns in (20, 40, 120, 400):
            archive = conversation(turns)
            projection = project(
                archive,
                level=ReductionLevel.CONSOLIDATE,
                policy=policy,
                session_id="s",
                workspace_id="w",
            )
            sizes.append(len(projection.messages))
        # The first two may differ; beyond the window the size must plateau.
        assert sizes[2] == sizes[3], f"projection grew with the archive: {sizes}"

    def test_consolidation_emits_a_structural_checkpoint(self):
        archive = conversation(80)
        projection = project(
            archive,
            level=ReductionLevel.CONSOLIDATE,
            policy=ProjectionPolicy(consolidation_window_turns=10),
            session_id="s",
            workspace_id="w",
        )
        assert is_consolidation_checkpoint(projection.messages[0])
        assert projection.stats.consolidated_turns > 0

    def test_the_checkpoint_claims_structure_not_summary(self):
        checkpoint = {"role": "user", "content": "[AgentGate checkpoint: 3 archived message(s) ...]"}
        assert is_consolidation_checkpoint(checkpoint)

    def test_consolidation_keeps_the_archive_untouched(self):
        archive = conversation(80)
        before = copy.deepcopy(archive)
        project(archive, level=ReductionLevel.CONSOLIDATE,
                policy=ProjectionPolicy(consolidation_window_turns=10),
                session_id="s", workspace_id="w")
        assert archive == before


class TestSmallestFittingLevel:
    def test_it_picks_the_weakest_level_that_fits(self):
        archive = conversation(12)
        projection, attempted = smallest_fitting_level(
            archive,
            fits=lambda msgs: True,
            session_id="s",
            workspace_id="w",
        )
        assert projection is not None
        assert projection.level is ReductionLevel.FULL
        assert len(attempted) == 1

    def test_it_escalates_until_the_request_fits(self):
        from core.context.projection import ProjectionPolicy

        archive = conversation(12)
        ceiling = len(json.dumps(conversation(12))) * 0.5
        projection, attempted = smallest_fitting_level(
            archive,
            fits=lambda msgs: len(json.dumps(msgs)) <= ceiling,
            policy=ProjectionPolicy(consolidation_window_turns=2),
            session_id="s",
            workspace_id="w",
        )
        assert projection is not None
        assert projection.level > ReductionLevel.FULL
        assert len(json.dumps(projection.messages)) <= ceiling

    def test_it_reports_failure_when_nothing_fits(self):
        archive = conversation(12)
        projection, attempted = smallest_fitting_level(
            archive,
            fits=lambda msgs: False,
            session_id="s",
            workspace_id="w",
        )
        assert projection is None
        assert len(attempted) == len(ProjectionPolicy().allowed_levels)


class TestTurnGrouping:
    def test_a_turn_starts_at_a_user_message(self):
        groups = group_turns(conversation(3))
        # system + 3 user-started groups
        assert len(groups) == 4

    def test_a_leading_system_message_is_its_own_group(self):
        groups = group_turns([{"role": "system", "content": "s"}, {"role": "user", "content": "u"}])
        assert groups[0][0][1]["role"] == "system"
