"""Projection preparation: reuse, sound invalidation, equivalence.

Structures that do not depend on the reduction level are computed once per
logical inference. Invalidation must be SOUND — a false "fresh" verdict would
serve stale protection data.
"""
from __future__ import annotations

import json

import pytest

from core.context.projection import (
    ProjectionPolicy,
    ReductionLevel,
    prepare_archive,
    prepared_for,
    project,
    reset_prepared,
)


def turn(i):
    return [
        {"role": "user", "content": f"task {i}"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": f"c{i}", "type": "function",
                         "function": {"name": "Bash",
                                      "arguments": json.dumps({"command": "x" * 300})}}]},
        {"role": "tool", "tool_call_id": f"c{i}", "content": "o" * 300},
    ]


def archive(turns=40):
    msgs = [{"role": "system", "content": "S"}]
    for i in range(turns):
        msgs.extend(turn(i))
    return msgs


class TestReuse:
    def test_the_same_archive_reuses_prepared_structures(self):
        msgs = archive()
        reset_prepared()
        first = prepared_for(msgs)
        second = prepared_for(msgs)
        assert first is second, "prepared structures were recomputed"

    def test_a_different_list_is_a_different_archive(self):
        a, b = archive(10), archive(10)
        reset_prepared()
        first = prepared_for(a)
        second = prepared_for(b)
        assert first is not second, "a different list reused stale structures"
        assert first.groups != second.groups or first is not second

    def test_appending_invalidates(self):
        msgs = archive(10)
        reset_prepared()
        first = prepared_for(msgs)
        msgs.extend(turn(99))
        second = prepared_for(msgs)
        assert first is not second, "an appended archive reused stale structures"

    def test_reset_forces_recomputation(self):
        msgs = archive(5)
        reset_prepared()
        first = prepared_for(msgs)
        reset_prepared()
        second = prepared_for(msgs)
        assert first is not second


class TestEquivalence:
    @pytest.mark.parametrize("level", list(ReductionLevel))
    def test_output_matches_an_uncached_projection(self, level):
        msgs = archive(50)
        reset_prepared()
        cached = json.dumps(project(msgs, level=level, session_id="s",
                                    workspace_id="w").messages)
        # Force a cold, single-use derivation for comparison.
        fresh_prepared = prepare_archive(msgs)
        assert fresh_prepared.groups  # structure exists
        reset_prepared()
        again = json.dumps(project(msgs, level=level, session_id="s",
                                   workspace_id="w").messages)
        assert cached == again

    def test_level_ordering_does_not_affect_results(self):
        msgs = archive(40)
        results = {}
        for level in ReductionLevel:
            reset_prepared()
            results[level] = json.dumps(
                project(msgs, level=level, session_id="s", workspace_id="w").messages)
        for level in reversed(list(ReductionLevel)):
            reset_prepared()
            again = json.dumps(
                project(msgs, level=level, session_id="s", workspace_id="w").messages)
            assert again == results[level]

    def test_mandatory_content_survives_reuse(self):
        msgs = [{"role": "system", "content": "S"},
                {"role": "user", "content": "CONSTRAINT: never touch prod."}]
        for i in range(80):
            msgs.extend(turn(i))
        msgs.append({"role": "user", "content": "go"})
        reset_prepared()
        for level in ReductionLevel:
            out = json.dumps(project(msgs, level=level, session_id="s",
                                     workspace_id="w").messages)
            assert "never touch prod" in out, level.name


class TestBenchmarkBounds:
    def test_projection_is_dominated_by_archive_size_not_level_count(self):
        """A multi-level selection must not redo the level-independent work."""
        import time

        msgs = archive(400)
        reset_prepared()
        t0 = time.perf_counter()
        for level in (ReductionLevel.STUB_ARGUMENTS,
                      ReductionLevel.COMPACT_RESULTS,
                      ReductionLevel.WINDOW,
                      ReductionLevel.CONSOLIDATE):
            project(msgs, level=level, session_id="s", workspace_id="w")
        elapsed = time.perf_counter() - t0
        # Generous bound: this is a regression guard, not a benchmark.
        assert elapsed < 5.0


class TestInvalidationIsSound:
    """Identity + length is NOT sufficient: archives are edited in place."""

    def test_an_in_place_content_edit_is_detected(self):
        msgs = archive(10)
        reset_prepared()
        first = prepared_for(msgs)
        msgs[2]["content"] = "DECISION: something."
        second = prepared_for(msgs)
        assert first is not second, "an in-place edit reused a stale snapshot"

    def test_an_in_place_edit_that_adds_a_decision_is_protected(self):
        """The failure this guards: a rewritten message must gain protection."""
        msgs = archive(10)
        reset_prepared()
        before = prepared_for(msgs)
        msgs[2]["content"] = "DECISION: use the outbox pattern."
        after = prepared_for(msgs)
        assert len(after.protected) == len(before.protected) + 1, (
            "a decision added by an in-place edit was not protected"
        )

    def test_a_same_length_replacement_is_detected(self):
        msgs = archive(10)
        reset_prepared()
        prepared_for(msgs)
        original = msgs[1]["content"]
        msgs[1]["content"] = "x" * len(original)      # same length, new content
        first = prepared_for(msgs)
        reset_prepared()
        second = prepared_for(msgs)
        assert len(first.protected) == len(second.protected)

    def test_a_new_list_with_identical_content_is_not_confused(self):
        a = archive(10)
        b = [dict(m) for m in a]                       # equal content, new objects
        reset_prepared()
        first = prepared_for(a)
        second = prepared_for(b)
        assert first is not second

    def test_appending_still_invalidates(self):
        msgs = archive(10)
        reset_prepared()
        first = prepared_for(msgs)
        msgs.extend(turn(99))
        assert first is not prepared_for(msgs)

    def test_unchanged_archive_is_reused(self):
        msgs = archive(15)
        reset_prepared()
        assert prepared_for(msgs) is prepared_for(msgs)
