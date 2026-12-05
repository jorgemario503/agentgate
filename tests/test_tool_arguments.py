"""CLM M2: tool-argument parsing and validation.

Before this, the parse function existed three times verbatim and collapsed six
distinct failures into ``{}``. The dispatcher then ran the handler, and handlers
treated a missing key as an intentional empty value: ``Write`` with no
``content`` wrote a zero-byte file and reported ``Wrote <path>``. The model was
told its operation succeeded.

The incident transcript records exactly this: message 4238's ``Write`` call was
88 bytes — ``file_path`` only, no ``content``.
"""
from __future__ import annotations

import pytest

from core.tools.arguments import (
    MAX_IDENTICAL_FAILURES,
    FailureSignature,
    ParseFailure,
    RepeatTracker,
    RepeatedFailure,
    classify_outcome,
    error_text,
    parse_arguments,
    prepare_arguments,
    validate_arguments,
)
from core.tools.registry import build_tools


class _Store:
    base = "/tmp"

    def get_session_meta(self, thread_id):
        return None


@pytest.fixture
def tools(tmp_path):
    return build_tools(str(tmp_path), _Store(), output_cap=8_000, bash_timeout=5)


class TestParsingPreservesFailureReason:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("", ParseFailure.ABSENT),
            (None, ParseFailure.ABSENT),
            ("   ", ParseFailure.ABSENT),
            ("{not json}", ParseFailure.MALFORMED),
            ('{"a": "unterminated', ParseFailure.MALFORMED),
            ("[1,2]", ParseFailure.NOT_AN_OBJECT),
            ("null", ParseFailure.NOT_AN_OBJECT),
            ('"just a string"', ParseFailure.NOT_AN_OBJECT),
        ],
    )
    def test_each_failure_has_its_own_kind(self, raw, expected):
        parsed = parse_arguments(raw)
        assert parsed.ok is False
        assert parsed.failure is expected

    def test_valid_object_parses(self):
        parsed = parse_arguments('{"command": "ls"}')
        assert parsed.ok is True
        assert parsed.args == {"command": "ls"}

    def test_already_parsed_dict_is_accepted(self):
        assert parse_arguments({"command": "ls"}).args == {"command": "ls"}

    def test_no_failure_collapses_to_the_same_value(self):
        """The specific defect: four problems must not all become {}."""
        kinds = {
            parse_arguments(raw).failure
            for raw in ("", "{bad}", "[1,2]", None)
        }
        assert len(kinds) == 3  # absent (x2) + malformed + not_an_object


class TestSchemaIsEnforcedBeforeDispatch:
    def test_missing_required_argument_is_refused(self, tools):
        parsed = prepare_arguments(tools["Write"], '{"file_path": "t.py"}')
        assert parsed.ok is False
        assert parsed.failure is ParseFailure.MISSING_REQUIRED
        assert "content" in parsed.message

    def test_an_intentionally_empty_string_is_allowed(self, tools):
        """An empty value is a choice; a missing key is not."""
        parsed = prepare_arguments(tools["Write"], '{"file_path": "t.py", "content": ""}')
        assert parsed.ok is True
        assert parsed.args["content"] == ""

    def test_wrong_type_is_refused(self, tools):
        parsed = prepare_arguments(tools["Bash"], '{"command": 123}')
        assert parsed.ok is False
        assert parsed.failure is ParseFailure.WRONG_TYPE
        assert "command" in parsed.message

    def test_boolean_is_not_a_number(self, tools):
        parsed = prepare_arguments(tools["Bash"], '{"command": true}')
        assert parsed.ok is False
        assert parsed.failure is ParseFailure.WRONG_TYPE

    def test_malformed_json_is_refused(self, tools):
        parsed = prepare_arguments(tools["Bash"], '{"command": ls}')
        assert parsed.ok is False
        assert parsed.failure is ParseFailure.MALFORMED

    def test_absent_arguments_are_refused(self, tools):
        parsed = prepare_arguments(tools["Bash"], "")
        assert parsed.ok is False
        assert parsed.failure is ParseFailure.ABSENT

    def test_unknown_tool_still_parses(self, tools):
        """A missing tool is the dispatcher's problem, not the parser's."""
        parsed = prepare_arguments(None, '{"command": "ls"}')
        assert parsed.ok is True

    def test_every_tool_with_required_args_declares_them(self, tools):
        for name, tool in tools.items():
            required = tool.schema["function"]["parameters"].get("required") or []
            if not required:
                continue
            # Omitting a required key must always be refused.
            parsed = prepare_arguments(tool, "{}")
            assert parsed.ok is False, name
            assert parsed.failure is ParseFailure.MISSING_REQUIRED, name


class TestNoSideEffectOnInvalidCall:
    def test_write_without_content_creates_no_file(self, tools, tmp_path):
        """The incident: 'Wrote <path>' for a zero-byte file must be impossible."""
        target = tmp_path / "ledger.py"
        parsed = prepare_arguments(
            tools["Write"], f'{{"file_path": "{target}"}}'
        )
        assert parsed.ok is False
        # The dispatcher refuses before the handler; simulate that contract.
        if parsed.ok:
            tools["Write"].handler(parsed.args)
        assert not target.exists(), "an invalid Write produced a side effect"
        assert not target.exists()

    def test_valid_write_still_works(self, tools, tmp_path):
        target = tmp_path / "ok.py"
        parsed = prepare_arguments(
            tools["Write"], f'{{"file_path": "{target}", "content": "x = 1"}}'
        )
        assert parsed.ok is True
        tools["Write"].handler(parsed.args)
        assert target.read_text() == "x = 1"


class TestRejectionMessageIsUseful:
    def test_error_text_names_the_tool_and_the_problem(self, tools):
        parsed = prepare_arguments(tools["Edit"], '{"file_path": "t.py"}')
        text = error_text("Edit", parsed)
        assert text.startswith("ERROR: invalid arguments for 'Edit'")
        assert "old_string" in text and "new_string" in text

    def test_rejection_is_distinguishable_from_a_handler_error(self, tools):
        invalid = error_text("Write", prepare_arguments(tools["Write"], "{}"))
        handled = "ERROR: old_string not found in /x"
        assert "invalid arguments" in invalid
        assert "invalid arguments" not in handled


class TestStatusComesFromStructuredOutcome:
    @pytest.mark.parametrize(
        "outcome,text,status,kind",
        [
            ({"status": "ok", "exit_code": 0}, "hi", "ok", ""),
            ({"status": "failed", "exit_code": 3}, "hi\n[exit 3]", "failed", "execution"),
            ({"status": "failed", "reason": "timeout"}, "ERROR: timed out", "failed", "timeout"),
            ({"status": "failed", "reason": "no_command"}, "ERROR: no command provided",
             "failed", "no_command"),
        ],
    )
    def test_a_structured_outcome_is_authoritative(self, outcome, text, status, kind):
        assert classify_outcome(outcome, text) == (status, kind)

    def test_prose_is_not_consulted_when_an_outcome_exists(self):
        """A failing exit code wins even if the text reads like success."""
        assert classify_outcome({"status": "failed", "exit_code": 1}, "all good") == (
            "failed", "execution")

    def test_a_successful_exit_wins_over_scary_text(self):
        assert classify_outcome({"status": "ok", "exit_code": 0},
                                "ERROR: harmless string in output") == ("ok", "")

    @pytest.mark.parametrize(
        "text,status,kind",
        [
            ("DENIED: not allowed", "failed", "denied"),
            ("ERROR: old_string not found", "failed", "handler_error"),
            ("Wrote /tmp/x", "ok", ""),
        ],
    )
    def test_prose_is_only_for_tools_without_an_outcome(self, text, status, kind):
        assert classify_outcome(None, text) == (status, kind)

    def test_non_string_result_is_not_a_failure(self):
        assert classify_outcome(None, None) == ("ok", "")


class TestRepeatedFailureIsBounded:
    def test_identical_failures_stop_at_the_limit(self):
        tracker = RepeatTracker()
        signature = FailureSignature("Bash", "absent", "no arguments")
        results = [tracker.record_failure(signature) for _ in range(MAX_IDENTICAL_FAILURES)]
        assert results[:-1] == [False] * (MAX_IDENTICAL_FAILURES - 1)
        assert results[-1] is True

    def test_a_success_resets_the_streak(self):
        tracker = RepeatTracker()
        signature = FailureSignature("Bash", "absent", "no arguments")
        for _ in range(MAX_IDENTICAL_FAILURES - 1):
            tracker.record_failure(signature)
        tracker.record_success()
        assert tracker.record_failure(signature) is False

    def test_a_different_failure_is_debugging_not_a_spiral(self):
        tracker = RepeatTracker()
        for i in range(10):
            reached = tracker.record_failure(
                FailureSignature("Bash", "handler_error", f"attempt {i}")
            )
            assert reached is False

    def test_a_different_tool_resets_the_streak(self):
        tracker = RepeatTracker()
        signature_a = FailureSignature("Bash", "absent", "x")
        for _ in range(MAX_IDENTICAL_FAILURES - 1):
            tracker.record_failure(signature_a)
        tracker.record_failure(FailureSignature("Read", "absent", "x"))
        assert tracker.count == 1

    def test_the_limit_is_small_enough_to_stop_a_spiral(self):
        """The incident made 15; the bound must bite well before that."""
        assert MAX_IDENTICAL_FAILURES <= 5

    def test_a_materially_different_alternative_proceeds(self):
        """F3 must not stop a model that changes approach."""
        tracker = RepeatTracker()
        stuck = FailureSignature("Edit", "no_match", "old_string not found")
        for _ in range(MAX_IDENTICAL_FAILURES - 1):
            tracker.record_failure(stuck)
        # Same tool, different failure kind: a genuinely new attempt.
        assert tracker.record_failure(
            FailureSignature("Edit", "ambiguous_match", "2 matches")) is False

    def test_switching_tool_proceeds(self):
        tracker = RepeatTracker()
        stuck = FailureSignature("Edit", "no_match", "x")
        for _ in range(MAX_IDENTICAL_FAILURES - 1):
            tracker.record_failure(stuck)
        assert tracker.record_failure(
            FailureSignature("Bash", "execution", "grep failed")) is False

    def test_failing_for_a_new_reason_keeps_going(self):
        """Debugging across different files is progress, not a spiral."""
        tracker = RepeatTracker()
        for path in ("a.py", "b.py", "c.py", "d.py", "e.py"):
            assert tracker.record_failure(
                FailureSignature("Edit", "no_match", path)) is False

    def test_the_same_failure_is_stopped(self):
        tracker = RepeatTracker()
        stuck = FailureSignature("Edit", "no_match", "same")
        results = [tracker.record_failure(stuck) for _ in range(MAX_IDENTICAL_FAILURES)]
        assert results[-1] is True

    def test_repeated_failure_is_distinct_from_a_handler_error(self):
        assert issubclass(RepeatedFailure, RuntimeError)
        assert not issubclass(RepeatedFailure, ValueError)


class TestOutcomeComesFromTheSameInvocation:
    """F4: an execution's status is returned by the call that did the work.

    Two earlier designs were rejected:
      * ``outcome(args)`` as a second callable — would re-execute the command;
      * ``Tool.last_outcome`` — per-*tool* state, so it went stale after a
        refused call and was overwritten by overlapping invocations.
    """

    def _tools(self, tmp_path):
        return build_tools(str(tmp_path), _Store(), output_cap=8_000, bash_timeout=2)

    def test_a_command_runs_exactly_once(self, tmp_path):
        tools = self._tools(tmp_path)
        marker = tmp_path / "runs.txt"
        tools["Bash"].execute({"command": f"echo x >> {marker}"})
        assert len(marker.read_text().splitlines()) == 1

    def test_a_nonzero_exit_is_a_structured_failure(self, tmp_path):
        result = self._tools(tmp_path)["Bash"].execute({"command": "exit 7"})
        assert result.status == "failed"
        assert result.outcome["exit_code"] == 7

    def test_a_successful_exit_is_structured_success(self, tmp_path):
        result = self._tools(tmp_path)["Bash"].execute({"command": "true"})
        assert result.status == "ok"
        assert result.outcome == {"status": "ok", "exit_code": 0}

    def test_failure_is_detected_without_reading_the_text(self, tmp_path):
        """The text may contain 'ERROR:' and still have succeeded."""
        result = self._tools(tmp_path)["Bash"].execute(
            {"command": "echo 'ERROR: not really'"})
        assert result.status == "ok"

    def test_a_timeout_is_reported_as_a_timeout(self, tmp_path):
        tools = build_tools(str(tmp_path), _Store(), output_cap=8_000, bash_timeout=1)
        result = tools["Bash"].execute({"command": "sleep 5"})
        assert result.status == "failed"
        assert result.failure_kind == "timeout"

    def test_no_state_is_shared_between_calls(self, tmp_path):
        """The old Tool.last_outcome went stale; the result cannot."""
        tools = self._tools(tmp_path)
        first = tools["Bash"].execute({"command": "exit 5"})
        second = tools["Bash"].execute({"command": "true"})
        assert first.status == "failed"
        assert second.status == "ok", "a later call must not inherit an earlier status"
        assert not hasattr(tools["Bash"], "last_outcome")

    def test_an_edit_match_failure_is_structured(self, tmp_path):
        """A non-Bash failure carries a status, not just prose."""
        tools = self._tools(tmp_path)
        target = tmp_path / "a.py"
        target.write_text("hello world")
        result = tools["Edit"].execute({
            "file_path": str(target), "old_string": "absent", "new_string": "x"})
        assert result.status == "failed"
        assert result.failure_kind == "no_match"
        assert result.outcome["matches"] == 0
        assert result.text.startswith("ERROR: old_string not found")

    def test_a_successful_edit_is_structured(self, tmp_path):
        tools = self._tools(tmp_path)
        target = tmp_path / "a.py"
        target.write_text("hello world")
        result = tools["Edit"].execute({
            "file_path": str(target), "old_string": "world", "new_string": "there"})
        assert result.status == "ok"
        assert result.outcome["matches"] == 1

    def test_every_work_performing_tool_returns_a_result(self, tmp_path):
        tools = self._tools(tmp_path)
        for name in ("Bash", "Read", "Write", "Edit", "Glob", "Grep"):
            assert tools[name].execute is not None, name

    def test_handler_text_matches_execute_text(self, tmp_path):
        """One source of truth: handler() is execute().text."""
        tools = self._tools(tmp_path)
        target = tmp_path / "a.py"
        target.write_text("abc")
        args = {"file_path": str(target), "old_string": "zzz", "new_string": "y"}
        assert tools["Edit"].handler(dict(args)) == tools["Edit"].execute(dict(args)).text

    def test_the_model_facing_text_is_unchanged(self, tmp_path):
        """F4 must not alter what the model sees."""
        tools = self._tools(tmp_path)
        text = tools["Bash"].handler({"command": "exit 3"})
        assert text.endswith("[exit 3]")
        assert "ERROR" not in text
