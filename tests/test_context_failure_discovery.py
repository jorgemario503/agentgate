"""CLM M1 remediation: historical failures must be discoverable.

Origin. Consolidation absorbed old failures into a checkpoint that stated a
count and asserted the archive was "retrievable by reference", while supplying
no reference and no way to enumerate the range. An old failure was therefore
invisible, unaddressed, and reachable only by a model that already knew where it
was — which it cannot.

Correction. The checkpoint carries a bounded, referenced digest of the newest
failures, and a `failure_index` surface makes the rest discoverable by query
without prior knowledge of any reference.
"""
from __future__ import annotations

import json

import pytest

from core.context.projection import (
    FailureIndex,
    FailureRecord,
    ProjectionPolicy,
    ReductionLevel,
    build_failure_records,
    project,
)


def failure_turn(index: int, *, objective: str | None = None, resolved_later=False) -> list[dict]:
    command = objective or f"migrate --step {index}"
    return [
        {"role": "user", "content": f"task {index}"},
        {"role": "assistant", "content": None,
         "tool_calls": [{
             "id": f"c{index}", "type": "function",
             "function": {"name": "Bash",
                          "arguments": json.dumps({"command": command})},
         }]},
        {"role": "tool", "tool_call_id": f"c{index}",
         "content": f"Traceback: migration {index} failed on table invoices_{index}"},
    ]


def archive_with_failures(count: int, *, total_turns: int | None = None) -> list[dict]:
    turns = total_turns or count
    messages = [{"role": "system", "content": "system"}]
    for i in range(turns):
        messages.extend(failure_turn(i))
    return messages


class TestDigestIsBounded:
    def test_the_failure_digest_does_not_grow_with_the_archive(self):
        """The FAILURE digest is bounded; the mandate block is not (deliberately).

        Mandates are preserved in full because an applicable constraint the
        model never sees cannot be honoured — that is the mandatory-preservation
        invariant, and it outranks a constant checkpoint size. Failures are
        different: they are supporting history that on-demand retrieval serves
        well, so their digest stays fixed.
        """
        failure_lines = []
        for count in (50, 200, 800):
            projection = project(
                archive_with_failures(count), level=ReductionLevel.CONSOLIDATE,
                policy=ProjectionPolicy(consolidation_window_turns=5),
                session_id="s", workspace_id="w",
            )
            content = projection.messages[0]["content"]
            failure_lines.append(sum(1 for line in content.splitlines()
                                     if "status=failed" in line))
        assert len(set(failure_lines)) == 1, (
            f"failure digest grew with the archive: {failure_lines}"
        )
        assert failure_lines[0] <= ProjectionPolicy().failure_digest_entries

    def test_the_queryable_index_is_bounded_regardless_of_archive_size(self):
        """`Projection.failure_index` is the reference list (data, not context).

        It is not sent to the provider, so it is not size-bounded; what must be
        bounded is the queryable surface built from the archive, which is what a
        model actually interacts with.
        """
        for count in (50, 400, 900):
            index = FailureIndex(
                build_failure_records(archive_with_failures(count),
                                      session_id="s", workspace_id="w")
            )
            assert len(index) <= FailureIndex.MAX_RECORDS
            assert len(index.query("", limit=50)) <= 50

    def test_the_digest_states_how_many_are_not_shown(self):
        projection = project(
            archive_with_failures(100), level=ReductionLevel.CONSOLIDATE,
            policy=ProjectionPolicy(consolidation_window_turns=5),
            session_id="s", workspace_id="w",
        )
        content = projection.messages[0]["content"]
        assert "not listed here" in content
        assert "failure index" in content

    def test_the_digest_omits_nothing_silently(self):
        """It must say when failures exist that it does not show."""
        projection = project(
            archive_with_failures(100), level=ReductionLevel.CONSOLIDATE,
            policy=ProjectionPolicy(consolidation_window_turns=5),
            session_id="s", workspace_id="w",
        )
        content = projection.messages[0]["content"]
        if "showing" in content:
            assert "not listed here" in content


class TestFailuresAreDiscoverable:
    def test_the_index_lists_failures_beyond_the_digest(self):
        archive = archive_with_failures(120)
        records = build_failure_records(archive, session_id="s", workspace_id="w")
        assert len(records) >= 100

    def test_a_model_can_find_a_failure_without_knowing_its_reference(self):
        """The core requirement: query by content, get a reference back."""
        archive = archive_with_failures(120)
        records = build_failure_records(archive, session_id="s", workspace_id="w")
        index = FailureIndex(records)

        # The model knows only what it is looking for.
        results = index.query("invoices_7")
        assert results, "a historical failure could not be found by description"
        assert results[0].reference.startswith("clm:")

    def test_an_old_failure_outside_the_window_is_findable(self):
        """Failure 3 is far outside a 5-turn consolidation window."""
        archive = archive_with_failures(200)
        records = build_failure_records(archive, session_id="s", workspace_id="w")
        index = FailureIndex(records)
        results = index.query("invoices_3")
        assert results, "a failure outside the consolidation window is undiscoverable"

    def test_the_query_returns_the_reference_for_retrieval(self):
        archive = archive_with_failures(60)
        records = build_failure_records(archive, session_id="s", workspace_id="w")
        index = FailureIndex(records)
        rendered = index.render("invoices_42")
        assert "ref=clm:" in rendered
        assert "invoices_42" in rendered

    def test_a_query_with_no_match_says_so_and_does_not_lie(self):
        archive = archive_with_failures(20)
        records = build_failure_records(archive, session_id="s", workspace_id="w")
        index = FailureIndex(records)
        rendered = index.render("nonexistent-topic-xyz")
        assert "No recorded failures match" in rendered
        assert str(len(records)) in rendered

    def test_an_empty_query_lists_the_most_recent(self):
        archive = archive_with_failures(40)
        records = build_failure_records(archive, session_id="s", workspace_id="w")
        index = FailureIndex(records)
        rendered = index.render("", limit=5)
        assert rendered.count("ref=clm:") == 5
        assert "invoices_39" in rendered   # newest last


class TestResolutionStatus:
    def test_a_failure_later_retried_successfully_is_marked_resolved(self):
        same_command = "migrate --step 1"
        messages = [{"role": "system", "content": "system"}]
        messages.extend([
            {"role": "user", "content": "first attempt"},
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "a1", "type": "function",
                             "function": {"name": "Bash",
                                          "arguments": json.dumps({"command": same_command})}}]},
            {"role": "tool", "tool_call_id": "a1", "content": "Traceback: failed"},
            {"role": "user", "content": "retry"},
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "a2", "type": "function",
                             "function": {"name": "Bash",
                                          "arguments": json.dumps({"command": same_command})}}]},
            {"role": "tool", "tool_call_id": "a2", "content": "success"},
        ])
        records = build_failure_records(messages, session_id="s", workspace_id="w")
        assert records, "the failure should be indexed"
        assert records[0].resolved is True

    def test_an_unretried_failure_stays_unresolved(self):
        archive = archive_with_failures(10)
        records = build_failure_records(archive, session_id="s", workspace_id="w")
        assert all(not r.resolved for r in records)


class TestIsolationAndSafety:
    def test_references_are_scoped_by_session_and_workspace(self):
        archive = archive_with_failures(10)
        a = build_failure_records(archive, session_id="s1", workspace_id="w1")
        b = build_failure_records(archive, session_id="s2", workspace_id="w1")
        assert {r.reference for r in a}.isdisjoint({r.reference for r in b})

    def test_the_index_holds_references_not_content(self):
        archive = archive_with_failures(30)
        records = build_failure_records(archive, session_id="s", workspace_id="w")
        for record in records:
            # The record names the failure; it does not carry the full body.
            assert len(record.reason) <= 120
            assert "Traceback" not in record.reason or len(record.reason) <= 120

    def test_the_index_is_bounded(self):
        archive = archive_with_failures(600)
        records = build_failure_records(archive, session_id="s", workspace_id="w")
        assert len(records) <= FailureIndex.MAX_RECORDS

    def test_index_records_are_not_executable_instructions(self):
        """A record is data. It carries no tool_call structure."""
        archive = archive_with_failures(10)
        records = build_failure_records(archive, session_id="s", workspace_id="w")
        rendered = FailureRecord.__annotations__.keys()
        assert "reference" in rendered
        assert "tool_calls" not in rendered
        assert all(isinstance(r.reference, str) for r in records)


class TestDigestContent:
    def test_the_digest_record_carries_the_required_fields(self):
        archive = archive_with_failures(100)
        projection = project(
            archive, level=ReductionLevel.CONSOLIDATE,
            policy=ProjectionPolicy(consolidation_window_turns=5),
            session_id="s", workspace_id="w",
        )
        content = projection.messages[0]["content"]
        assert "tool " in content or "tool=" in content
        assert "status=" in content
        assert "ref=clm:" in content
        assert "ref=clm:" in content
