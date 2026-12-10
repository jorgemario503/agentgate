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


def test_mandate_index_retains_the_newest_entries():
    index = FailureIndex()
    index.add_mandates(
        (str(i), f"constraint-{i}") for i in range(index.MAX_MANDATE_RECORDS + 1)
    )

    assert index.query_mandates("constraint-0") == []
    assert index.query_mandates(limit=1) == [
        (str(index.MAX_MANDATE_RECORDS), f"constraint-{index.MAX_MANDATE_RECORDS}"),
    ]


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


# ---------------------------------------------------------------------------
# Structured execution evidence for `failure_index`
# ---------------------------------------------------------------------------
#
# The classifier used to read only the tool result *text*. Two consequences,
# both reproduced before this change:
#   - a Bash call that exited 0 but quoted an error in its output was reported
#     to the model as an unresolved failure;
#   - a real failure whose text carried no marker was invisible.
#
# These tests drive the `failure_index` handler the model actually calls, not a
# helper, so the assertion is about what the model is told.

from core.tools.arguments import ExecutionLog, ExecutionRecord
from core.tools.registry import _make_failure_index


def _call(call_id, name, args):
    return {"role": "assistant", "content": None,
             "tool_calls": [{"id": call_id, "type": "function",
                             "function": {"name": name,
                                          "arguments": json.dumps(args)}}]}


def _result(call_id, text):
    return {"role": "tool", "tool_call_id": call_id, "content": text}


def _log(*records):
    log = ExecutionLog()
    for rec in records:
        log.record(rec)
    return log


def _failure_index(archive, executions=None) -> str:
    """What `failure_index` returns for this archive, as the model sees it."""
    records = build_failure_records(
        archive, session_id="s", workspace_id="w", executions=executions,
    )
    return _make_failure_index(lambda: FailureIndex(records))({"query": "", "limit": 5})


class TestStructuredEvidenceOverridesText:
    def test_a_passing_command_quoting_an_error_is_not_a_failure(self):
        """Bash exited 0; the error text belongs to a fixture it printed."""
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "run the tests"},
            _call("c1", "Bash", {"command": "pytest tests/"}),
            _result("c1", "1 passed\n[fixture] error: expected 2 got 3"),
        ]
        # Legacy text classification calls this a failure...
        assert "recorded failure" in _failure_index(archive)
        # ...but the execution record knows the command succeeded.
        out = _failure_index(archive, _log(ExecutionRecord("c1", "Bash", "ok")))
        assert "No consolidated failures" in out

    def test_a_real_failure_with_marker_free_output_is_reported(self):
        """Edit returned failure_kind=no_match, but said so in plain words."""
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "apply the edit"},
            _call("c1", "Edit", {"file_path": "a.py",
                                 "old_string": "x", "new_string": "y"}),
            _result("c1", "Could not apply the change."),
        ]
        # Legacy text classification cannot see it...
        assert "No consolidated failures" in _failure_index(archive)
        # ...the structured record can.
        out = _failure_index(archive, _log(
            ExecutionRecord("c1", "Edit", "failed", failure_kind="no_match")))
        assert "recorded failure" in out
        assert "no_match" not in out, "failure_index reports the reason, not the kind"

    def test_removing_the_records_restores_legacy_classification(self):
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "run"},
            _call("c1", "Bash", {"command": "pytest"}),
            _result("c1", "1 passed\nerror: expected 2"),
        ]
        suppressed = _failure_index(archive, _log(ExecutionRecord("c1", "Bash", "ok")))
        legacy_none = _failure_index(archive, None)
        legacy_empty = _failure_index(archive, ExecutionLog())
        assert "No consolidated failures" in suppressed
        assert "recorded failure" in legacy_none
        assert legacy_none == legacy_empty, (
            "an empty log must behave exactly like no log at all"
        )

    def test_a_handler_that_only_returns_text_still_uses_the_text_scan(self):
        """No record written -> the pre-existing behaviour, unchanged."""
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "edit"},
            _call("c1", "Edit", {"file_path": "a.py"}),
            _result("c1", "ERROR: old_string not found"),
        ]
        out = _failure_index(archive, ExecutionLog())
        assert "recorded failure" in out


class TestSkippedAndOrderingCannotClearAFailure:
    CMD = {"command": "migrate --step 1"}

    def _failed_then(self, second_id, second_text):
        return [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "go"},
            _call("c1", "Bash", self.CMD),
            _result("c1", "Traceback: boom"),
            _call(second_id, "Bash", self.CMD),
            _result(second_id, second_text),
        ]

    def test_a_skipped_retry_does_not_resolve_the_failure(self):
        """Skipped is neither a failure nor a success.

        The skip notice contains no failure marker, so a text scan reads it as
        a success and clears the real failure behind it.
        """
        archive = self._failed_then("c2", "SKIPPED: tool loop stopped")
        log = _log(
            ExecutionRecord("c1", "Bash", "failed", failure_kind="execution"),
            ExecutionRecord("c2", "Bash", "skipped", failure_kind="loop_stopped",
                            executed=False),
        )
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=log)
        assert records, "the real failure must still be indexed"
        assert all(not r.resolved for r in records)

    def test_an_earlier_success_does_not_resolve_a_later_failure(self):
        """Only a success that happened *later* can resolve a failure."""
        archive = self._failed_then("c2", "Traceback: boom")
        # c1 succeeded, c2 failed — the success is before the failure.
        archive[3] = _result("c1", "ok, clean output")
        log = _log(ExecutionRecord("c1", "Bash", "ok"),
                   ExecutionRecord("c2", "Bash", "failed"))
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=log)
        assert records
        assert all(not r.resolved for r in records), (
            "a success that preceded the failure must not clear it"
        )

    def test_a_later_success_does_resolve_an_earlier_failure(self):
        archive = self._failed_then("c2", "ok, clean output")
        log = _log(ExecutionRecord("c1", "Bash", "failed"),
                   ExecutionRecord("c2", "Bash", "ok"))
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=log)
        assert records
        assert records[0].resolved is True


class TestExecutionLogLookup:
    """The bounded lookup: unambiguous, describing a real outcome, or nothing."""

    def test_unknown_id_returns_no_answer(self):
        assert ExecutionLog().outcome_kind("nope") is None

    def test_a_verdict_is_returned(self):
        log = _log(ExecutionRecord("c1", "Bash", "ok"),
                   ExecutionRecord("c2", "Bash", "failed"))
        assert log.outcome_kind("c1") == "ok"
        assert log.outcome_kind("c2") == "failed"

    def test_a_skipped_call_is_reported_as_skipped_not_unknown(self):
        log = _log(ExecutionRecord("c1", "Bash", "skipped", executed=False))
        assert log.outcome_kind("c1") == "skipped"
        # The boolean form cannot express this, so it declines.
        assert log.outcome_for("c1") is None

    def test_duplicate_ids_are_ambiguous_and_decline(self):
        log = _log(ExecutionRecord("c1", "Bash", "ok"),
                   ExecutionRecord("c1", "Bash", "failed"))
        assert log.outcome_kind("c1") is None

    def test_a_status_that_is_not_a_verdict_declines(self):
        log = _log(ExecutionRecord("c1", "Bash", "interrupted"))
        assert log.outcome_kind("c1") is None

    def test_the_lookup_is_bounded_with_the_log(self):
        log = ExecutionLog(limit=2)
        for i in range(5):
            log.record(ExecutionRecord(f"c{i}", "Bash", "ok"))
        assert log.outcome_kind("c0") is None, "evicted record must not answer"
        assert log.outcome_kind("c4") == "ok"


# ---------------------------------------------------------------------------
# Review follow-up: text-only handlers, id collisions, operation identity
# ---------------------------------------------------------------------------

from core.tools.arguments import TEXT_ONLY_STATUS


class TestTextOnlyHandlersKeepTheFallback:
    """A handler that returns only a string supplies no verdict.

    ``ToolResult.status`` defaults to ``"ok"``, so wrapping a plain handler's
    string recorded every such call as a success — including one whose text was
    ``"ERROR: …"``. ``tool_result_read`` is exactly that shape.
    """

    def test_an_error_from_a_text_only_handler_is_reported(self):
        from core.context.tool_pipeline import tool_result_read_handler
        from core.tools.registry import Tool, _tool_schema

        class _Unavailable:
            def read_original(self, artifact_id, offset=0, limit=0):
                raise PermissionError("not this session")

        handler = tool_result_read_handler(_Unavailable())
        text = handler({"artifact_id": "clm:deadbeef"})
        assert text.startswith("ERROR:"), "fixture must produce an error"

        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "retrieve the original"},
            _call("c1", "tool_result_read", {"artifact_id": "clm:deadbeef"}),
            _result("c1", text),
        ]
        # The record the runner writes for a text-only handler.
        log = _log(ExecutionRecord("c1", "tool_result_read", TEXT_ONLY_STATUS))

        out = _failure_index(archive, log)
        assert "recorded failure" in out, (
            "a real error from a text-only handler must not be suppressed"
        )
        # And the fallback agrees with legacy classification.
        assert out == _failure_index(archive, None)

    def test_the_log_declines_a_text_only_record(self):
        log = _log(ExecutionRecord("c1", "tool_result_read", TEXT_ONLY_STATUS))
        assert log.outcome_kind("c1") is None
        assert log.outcome_for("c1") is None


class TestAmbiguousIdsAcrossTheTranscript:
    """A retained result and a newer one can share a call id.

    A call id is unique only within one assistant message. The execution log
    holds one record per id, so when the archive holds the id twice that record
    cannot say which occurrence it describes — the match must decline.
    """

    def test_a_reused_id_declines_the_structured_match(self):
        log = _log(ExecutionRecord("c1", "Bash", "ok"))
        assert log.outcome_kind("c1", transcript_occurrences=2) is None
        # One occurrence is unambiguous and still answers.
        assert log.outcome_kind("c1", transcript_occurrences=1) == "ok"

    def test_an_older_failure_sharing_an_id_is_preserved(self):
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "migrate"},
            _call("c1", "Bash", {"command": "migrate --step 1"}),
            _result("c1", "Traceback: boom"),
            _call("c1", "Bash", {"command": "migrate --step 2"}),
            _result("c1", "ok, clean"),
        ]
        log = _log(ExecutionRecord("c1", "Bash", "ok"))
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=log)
        assert records, "the older failure must survive an id collision"
        assert all(not r.resolved for r in records), (
            "a success for a DIFFERENT operation must not resolve it"
        )

    def test_each_result_is_attributed_to_its_own_call(self):
        """The older failure keeps the OLD arguments, not the newer ones."""
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "migrate"},
            _call("c1", "Bash", {"command": "migrate --step 1"}),
            _result("c1", "Traceback: boom"),
            _call("c1", "Bash", {"command": "migrate --step 2"}),
            _result("c1", "ok, clean"),
        ]
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=None)
        assert records
        assert "step 1" in records[0].objective, (
            f"attributed to the wrong call: {records[0].objective!r}"
        )

    def test_a_reused_id_with_the_same_operation_still_resolves(self):
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "migrate"},
            _call("c1", "Bash", {"command": "migrate --step 1"}),
            _result("c1", "Traceback: boom"),
            _call("c1", "Bash", {"command": "migrate --step 1"}),
            _result("c1", "ok, clean"),
        ]
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=None)
        assert records and records[0].resolved is True


class TestResolutionUsesOperationIdentity:
    """A success resolves a failure only for the SAME operation.

    The display objective names one identifying argument (for ``Edit``, the
    file path), so two different edits to one file shared an identity and a
    successful one resolved a failed one that never actually worked.
    """

    def _edit_archive(self, first_args, second_args):
        return [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "edit it"},
            _call("c1", "Edit", first_args),
            _result("c1", "Traceback: no_match"),
            _call("c2", "Edit", second_args),
            _result("c2", "ok, applied"),
        ]

    #: Same file, different replacement — a genuinely different operation.
    DIFFERENT = (
        {"file_path": "a.py", "old_string": "x", "new_string": "FIRST"},
        {"file_path": "a.py", "old_string": "y", "new_string": "SECOND"},
    )
    #: Byte-identical arguments — the same operation retried.
    SAME = (
        {"file_path": "a.py", "old_string": "x", "new_string": "SAME"},
        {"file_path": "a.py", "old_string": "x", "new_string": "SAME"},
    )

    def test_a_different_replacement_does_not_resolve(self):
        archive = self._edit_archive(*self.DIFFERENT)
        log = _log(ExecutionRecord("c1", "Edit", "failed"),
                   ExecutionRecord("c2", "Edit", "ok"))
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=log)
        assert records
        assert all(not r.resolved for r in records), (
            "an edit with different arguments is a different operation"
        )

    def test_the_same_operation_still_resolves(self):
        archive = self._edit_archive(*self.SAME)
        log = _log(ExecutionRecord("c1", "Edit", "failed"),
                   ExecutionRecord("c2", "Edit", "ok"))
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=log)
        assert records and records[0].resolved is True

    def test_the_short_preview_is_still_the_display_objective(self):
        """Identity is the full operation; display stays short."""
        archive = self._edit_archive(*self.DIFFERENT)
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=None)
        assert records
        assert records[0].objective == "file_path=a.py"
        assert len(records[0].objective) <= 60


class TestPairingIsBatchLocal:
    """A result may only claim a call from its own preceding assistant batch.

    A transcript-wide queue let a call announced and never answered in an older
    turn stay pending, then claim the result of a newer call that reused the id
    — so the newer operation was reported under the older call's arguments.
    """

    def test_an_unanswered_call_cannot_claim_a_later_result(self):
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "turn one"},
            # Announced, never answered — interrupted turn.
            _call("c1", "Bash", {"command": "migrate --step 1"}),
            {"role": "user", "content": "turn two"},
            # A new call reuses the id and IS answered.
            _call("c1", "Bash", {"command": "migrate --step 9"}),
            _result("c1", "Traceback: boom"),
        ]
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=None)
        assert records, "the answered call's failure must be recorded"
        assert records[0].objective == "command=migrate --step 9", (
            f"attributed to the wrong turn: {records[0].objective!r}"
        )

    def test_a_result_with_no_call_in_its_batch_is_unattributed(self):
        """Left unattributed rather than reaching back into an older batch."""
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "turn one"},
            _call("c9", "Bash", {"command": "unrelated"}),
            {"role": "user", "content": "turn two"},
            # No assistant batch announces c1 in this turn.
            _result("c1", "Traceback: boom"),
        ]
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=None)
        assert records, "the failure itself is still recorded"
        assert records[0].tool == ""
        assert records[0].objective == ""

    def test_results_pair_within_one_batch(self):
        """Two results in one batch pair with their own calls, in order."""
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "a1", "type": "function",
                 "function": {"name": "Bash",
                              "arguments": json.dumps({"command": "first"})}},
                {"id": "a2", "type": "function",
                 "function": {"name": "Bash",
                              "arguments": json.dumps({"command": "second"})}},
            ]},
            _result("a2", "Traceback: two"),
            _result("a1", "Traceback: one"),
        ]
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=None)
        objectives = sorted(r.objective for r in records)
        assert objectives == ["command=first", "command=second"]

    def test_ambiguous_structured_records_still_decline(self):
        """The existing ambiguity check is unchanged by batch-local pairing."""
        log = _log(ExecutionRecord("c1", "Bash", "ok"))
        assert log.outcome_kind("c1", transcript_occurrences=2) is None


class TestOnePairingRuleForEverything:
    """A result may use structured evidence, or join resolution, only if it
    pairs with a call in its own assistant batch.

    Three consequences, each reproduced on `41ccb3c`:

    1. unmatched results all shared one neutral key, so an unmatched success
       resolved an unrelated unmatched failure;
    2. an unmatched result still consulted the execution log, so a same-id
       record marked ``ok`` suppressed a real error in its own text;
    3. a user message did not close the batch, so a result after a new user
       turn claimed the previous turn's unanswered call.
    """

    def test_an_unmatched_success_cannot_resolve_an_unmatched_failure(self):
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "go"},
            # Neither result has an announcing call in the batch.
            _result("c1", "Traceback: failed"),
            _result("c2", "all good"),
        ]
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=None)
        assert len(records) == 1
        assert records[0].resolved is False, (
            "two unmatched results share no operation; one cannot resolve the other"
        )
        assert records[0].tool == "" and records[0].objective == ""

    def test_a_same_id_log_record_cannot_suppress_an_unmatched_error(self):
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "retrieve"},
            _result("c1", "ERROR: artifact not accessible for this session."),
        ]
        # A record for the same id says ok — but the archive never pairs this
        # result with a call, so the log cannot say which occurrence it is.
        log = _log(ExecutionRecord("c1", "tool_result_read", "ok"))
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=log)
        assert records, "an unmatched result must fall back to its own text"
        assert records[0].resolved is False
        assert "artifact not accessible" in records[0].reason

    def test_a_result_after_a_user_message_cannot_claim_the_old_batch(self):
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "turn one"},
            _call("c1", "Bash", {"command": "old --x"}),
            # The user speaks again: turn one is over, its call unanswered.
            {"role": "user", "content": "turn two"},
            _result("c1", "Traceback: boom"),
        ]
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=None)
        assert records, "the failure is still reported"
        assert records[0].tool == "", (
            f"claimed the closed turn's call: tool={records[0].tool!r}"
        )
        assert records[0].objective == ""
        assert records[0].resolved is False

    def test_a_matched_result_still_pairs_normally(self):
        """The rule must not disable ordinary pairing."""
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "go"},
            _call("c1", "Bash", {"command": "run"}),
            _result("c1", "Traceback: boom"),
        ]
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=None)
        assert records and records[0].tool == "Bash"
        assert records[0].objective == "command=run"

    def test_a_matched_success_still_resolves_a_matched_failure(self):
        archive = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "Bash",
                              "arguments": json.dumps({"command": "run"})}}]},
            _result("c1", "Traceback: boom"),
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c2", "type": "function",
                 "function": {"name": "Bash",
                              "arguments": json.dumps({"command": "run"})}}]},
            _result("c2", "ok, clean"),
        ]
        records = build_failure_records(
            archive, session_id="s", workspace_id="w", executions=None)
        assert records and records[0].resolved is True
